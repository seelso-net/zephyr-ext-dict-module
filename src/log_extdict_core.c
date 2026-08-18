/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief extdict dictionary core: image validation and string lookup.
 *
 * A log string is identified by its link-time address, so the lookup is a
 * plain offset read into the image: file_off + (addr - base). No in-RAM index
 * is built; a small LRU cache holds the strings that were used recently.
 *
 * Threading: every entry point runs in a single context - the logging thread,
 * or the panicking context once log_extdict_panic() has been called (the log
 * thread no longer runs at that point). Nothing here locks; the state, the
 * cache, the read buffer and the statistics are plain statics.
 *
 * This file must never dereference an address that belongs to the dictionary:
 * with CONFIG_LOG_FMT_SECTION_STRIP the log_strings section is linked into a
 * non-loadable region that is absent from the firmware image, and reading it
 * on target faults.
 */

#define _POSIX_C_SOURCE 200809L /* For strnlen() */

#include <errno.h>
#include <string.h>

#include <zephyr/toolchain.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/util.h>
#include <zephyr/version.h>

#include <zephyr_extdict/log_extdict.h>

#include "log_extdict_internal.h"

BUILD_ASSERT(sizeof(struct extdict_hdr) == EXTDICT_HEADER_LEN,
	     "extdict header must be 64 packed bytes");
BUILD_ASSERT(sizeof(struct extdict_region) == 16, "extdict region entry must be 16 packed bytes");
BUILD_ASSERT(CONFIG_LOG_EXTDICT_READ_CHUNK >= 4, "LOG_EXTDICT_READ_CHUNK is too small");
BUILD_ASSERT(CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE <= 256,
	     "LOG_EXTDICT_CACHE_SLOT_SIZE must fit a uint8_t length");

/* The image is written in the target's byte order; flag bit 0 says which. */
#if defined(__BYTE_ORDER__) && (__BYTE_ORDER__ == __ORDER_BIG_ENDIAN__)
#define EXTDICT_ENDIAN_FLAG EXTDICT_FLAG_BIG_ENDIAN
#else
#define EXTDICT_ENDIAN_FLAG 0U
#endif

#ifdef CONFIG_LOG_FMT_SECTION_STRIP
/* Linked to the DEVNULL region: address range only, never dereference. */
extern char _log_strings_list_start[];
extern char _log_strings_list_end[];
#endif

static struct {
	enum log_extdict_state state;
	/* Cached log_extdict_init() result once the state is final. */
	int init_ret;
	bool panic;
	uint8_t region_count;
	struct extdict_region regions[CONFIG_LOG_EXTDICT_MAX_REGIONS] __aligned(4);
	uint64_t build_id;
	char build_str[EXTDICT_BUILD_STR_SZ + 1];
} dict;

static struct log_extdict_stats stats;

/* Shared by header, CRC and string reads - single context, so no reentrancy. */
static uint8_t extdict_rd_buf[CONFIG_LOG_EXTDICT_READ_CHUNK] __aligned(4);

/* ------------------------------------------------------------------ storage */

#ifdef CONFIG_LOG_EXTDICT_IO_FLASH_MAP

#include <zephyr/storage/flash_map.h>

#if !PARTITION_EXISTS(log_dict_partition)
#error "CONFIG_LOG_EXTDICT_IO_FLASH_MAP needs a fixed partition with the node label " \
	"'log_dict_partition'. Add one to the flash controller's fixed-partitions node " \
	"(a board overlay is enough), or select CONFIG_LOG_EXTDICT_IO_CUSTOM instead."
#endif

static const struct flash_area *extdict_fa;

static int extdict_io_open(void)
{
	int rc;

	if (extdict_fa != NULL) {
		return 0;
	}

	rc = flash_area_open(PARTITION_ID(log_dict_partition), &extdict_fa);
	if (rc != 0) {
		extdict_fa = NULL;
		return -EIO;
	}

	if (!flash_area_device_is_ready(extdict_fa)) {
		flash_area_close(extdict_fa);
		extdict_fa = NULL;
		return -EIO;
	}

	return 0;
}

static uint32_t extdict_io_size(void)
{
	return (extdict_fa != NULL) ? (uint32_t)extdict_fa->fa_size : 0U;
}

static int extdict_io_read(uint32_t off, void *dst, size_t len)
{
	if (extdict_fa == NULL) {
		return -EIO;
	}

	/* flash_area_read() asserts on out-of-bounds; callers bound by size. */
	return (flash_area_read(extdict_fa, (off_t)off, dst, len) == 0) ? 0 : -EIO;
}

#else /* CONFIG_LOG_EXTDICT_IO_CUSTOM */

static const struct log_extdict_io *extdict_io;

int log_extdict_set_io(const struct log_extdict_io *io)
{
	/* IO_ERROR is recoverable by design (the storage may come back), and
	 * with a custom reader "coming back" means registering it - possibly
	 * after something already triggered a lookup. Only a settled
	 * dictionary refuses a new reader.
	 */
	if (dict.state != LOG_EXTDICT_UNINIT && dict.state != LOG_EXTDICT_IO_ERROR) {
		return -EALREADY;
	}

	dict.state = LOG_EXTDICT_UNINIT;

	if (io == NULL || io->read == NULL || io->size == 0U) {
		return -EINVAL;
	}

	extdict_io = io;

	return 0;
}

static int extdict_io_open(void)
{
	return (extdict_io != NULL) ? 0 : -EIO;
}

static uint32_t extdict_io_size(void)
{
	return (extdict_io != NULL) ? extdict_io->size : 0U;
}

static int extdict_io_read(uint32_t off, void *dst, size_t len)
{
	if (extdict_io == NULL) {
		return -EIO;
	}

	return (extdict_io->read(extdict_io->ctx, off, dst, len) == 0) ? 0 : -EIO;
}

#endif /* CONFIG_LOG_EXTDICT_IO_FLASH_MAP */

/* -------------------------------------------------------------------- cache */

#if CONFIG_LOG_EXTDICT_CACHE_SLOTS > 0

struct extdict_cache_slot {
	uint32_t addr; /* 0 marks the slot as empty */
	uint32_t age;
	uint8_t len;
	char str[CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE];
};

static struct extdict_cache_slot extdict_cache[CONFIG_LOG_EXTDICT_CACHE_SLOTS];
static uint32_t extdict_cache_tick;

static void extdict_cache_clear(void)
{
	memset(extdict_cache, 0, sizeof(extdict_cache));
	extdict_cache_tick = 0U;
}

/* Copies the cached string (truncated to buflen - 1) and reports its length. */
static bool extdict_cache_get(uintptr_t addr, char *buf, size_t buflen, size_t *len)
{
	for (int i = 0; i < CONFIG_LOG_EXTDICT_CACHE_SLOTS; i++) {
		struct extdict_cache_slot *s = &extdict_cache[i];
		size_t n;

		if (s->addr == 0U || (uintptr_t)s->addr != addr) {
			continue;
		}

		n = MIN((size_t)s->len, buflen - 1U);
		memcpy(buf, s->str, n);
		buf[n] = '\0';
		*len = n;
		s->age = ++extdict_cache_tick;

		return true;
	}

	return false;
}

/* Only complete strings that fit a slot are cached. */
static void extdict_cache_put(uintptr_t addr, const char *str, size_t len)
{
	struct extdict_cache_slot *victim = &extdict_cache[0];

	if (addr == 0U || (uintptr_t)(uint32_t)addr != addr ||
	    len >= CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE) {
		return;
	}

	for (int i = 0; i < CONFIG_LOG_EXTDICT_CACHE_SLOTS; i++) {
		struct extdict_cache_slot *s = &extdict_cache[i];

		if (s->addr == 0U) {
			victim = s;
			break;
		}

		if (s->age < victim->age) {
			victim = s;
		}
	}

	victim->addr = (uint32_t)addr;
	victim->len = (uint8_t)len;
	victim->age = ++extdict_cache_tick;
	memcpy(victim->str, str, len);
	victim->str[len] = '\0';
}

#else /* no cache */

static inline void extdict_cache_clear(void)
{
}

static inline bool extdict_cache_get(uintptr_t addr, char *buf, size_t buflen, size_t *len)
{
	ARG_UNUSED(addr);
	ARG_UNUSED(buf);
	ARG_UNUSED(buflen);
	ARG_UNUSED(len);

	return false;
}

static inline void extdict_cache_put(uintptr_t addr, const char *str, size_t len)
{
	ARG_UNUSED(addr);
	ARG_UNUSED(str);
	ARG_UNUSED(len);
}

#endif /* CONFIG_LOG_EXTDICT_CACHE_SLOTS > 0 */

/* ------------------------------------------------------------------ helpers */

static bool extdict_serving(void)
{
	if (dict.state == LOG_EXTDICT_READY) {
		return true;
	}

	return (dict.state == LOG_EXTDICT_MISMATCH) &&
	       !IS_ENABLED(CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH);
}

static const struct extdict_region *extdict_find_region(uintptr_t addr)
{
	for (uint8_t i = 0U; i < dict.region_count; i++) {
		const struct extdict_region *r = &dict.regions[i];
		uintptr_t base = (uintptr_t)r->base;

		if (addr >= base && (addr - base) < (uintptr_t)r->len) {
			return r;
		}
	}

	return NULL;
}

/* --------------------------------------------------------------------- init */

static int extdict_load(void)
{
	struct extdict_hdr hdr __aligned(4);
	uint64_t payload_len = 0U;
	uint32_t img_size;
	bool mismatch = false;
	uint8_t i;

	dict.region_count = 0U;
	dict.build_id = 0U;
	dict.build_str[0] = '\0';
	extdict_cache_clear();

	if (extdict_io_open() != 0) {
		stats.io_errors++;
		dict.state = LOG_EXTDICT_IO_ERROR;
		return -EIO;
	}

	img_size = extdict_io_size();
	if (img_size < EXTDICT_HEADER_LEN) {
		dict.state = LOG_EXTDICT_NO_DICT;
		return -ENOENT;
	}

	if (extdict_io_read(0U, &hdr, sizeof(hdr)) != 0) {
		stats.io_errors++;
		dict.state = LOG_EXTDICT_IO_ERROR;
		return -EIO;
	}

	if (hdr.magic[0] != EXTDICT_MAGIC0 || hdr.magic[1] != EXTDICT_MAGIC1 ||
	    hdr.magic[2] != EXTDICT_MAGIC2 || hdr.magic[3] != EXTDICT_MAGIC3) {
		dict.state = LOG_EXTDICT_NO_DICT;
		return -ENOENT;
	}

	/* Everything past the magic is stored in the target's byte order, so a
	 * foreign-endian image already fails the version/header_len check; the
	 * flag is checked as well to give the generator a hard contract.
	 */
	if (hdr.version != EXTDICT_VERSION || hdr.header_len != EXTDICT_HEADER_LEN ||
	    (hdr.flags & EXTDICT_FLAG_BIG_ENDIAN) != EXTDICT_ENDIAN_FLAG) {
		dict.state = LOG_EXTDICT_NO_DICT;
		return -EINVAL;
	}

	/* region_count 0 is a valid empty image: the generator emits one with
	 * --allow-empty on builds whose linker keeps log_strings inside rodata
	 * (no CONFIG_LOG_FMT_SECTION_STRIP support). Every lookup then falls
	 * through to the direct-read path.
	 */
	if (hdr.region_count > CONFIG_LOG_EXTDICT_MAX_REGIONS) {
		dict.state = LOG_EXTDICT_NO_DICT;
		return -EINVAL;
	}

	if ((uint64_t)hdr.header_len +
	    (uint64_t)hdr.region_count * sizeof(struct extdict_region) > (uint64_t)img_size) {
		dict.state = LOG_EXTDICT_NO_DICT;
		return -EINVAL;
	}

	if (hdr.region_count > 0U &&
	    extdict_io_read(hdr.header_len, dict.regions,
			    (size_t)hdr.region_count * sizeof(struct extdict_region)) != 0) {
		stats.io_errors++;
		dict.state = LOG_EXTDICT_IO_ERROR;
		return -EIO;
	}

	for (i = 0U; i < hdr.region_count; i++) {
		const struct extdict_region *r = &dict.regions[i];

		/* Bound every region against the image and the address space;
		 * overlap is the generator's problem, corruption is ours.
		 */
		if (r->len == 0U || r->file_off < hdr.header_len ||
		    (uint64_t)r->file_off + (uint64_t)r->len > (uint64_t)img_size ||
		    (uint64_t)r->base + (uint64_t)r->len > (uint64_t)UINT32_MAX + 1U) {
			dict.state = LOG_EXTDICT_NO_DICT;
			return -EINVAL;
		}

		payload_len += r->len;
	}

	if (payload_len != (uint64_t)hdr.payload_len) {
		dict.state = LOG_EXTDICT_NO_DICT;
		return -EINVAL;
	}

#ifdef CONFIG_LOG_EXTDICT_VERIFY_CRC
	if ((hdr.flags & EXTDICT_FLAG_HAS_CRC) != 0U) {
		uint32_t crc = 0U;

		for (i = 0U; i < hdr.region_count; i++) {
			const struct extdict_region *r = &dict.regions[i];
			uint32_t done = 0U;

			while (done < r->len) {
				size_t n = MIN(sizeof(extdict_rd_buf), (size_t)(r->len - done));

				if (extdict_io_read(r->file_off + done, extdict_rd_buf, n) != 0) {
					stats.io_errors++;
					dict.state = LOG_EXTDICT_IO_ERROR;
					return -EIO;
				}

				crc = crc32_ieee_update(crc, extdict_rd_buf, n);
				done += (uint32_t)n;
			}
		}

		if (crc != hdr.payload_crc32) {
			dict.state = LOG_EXTDICT_NO_DICT;
			return -EINVAL;
		}
	}
#endif /* CONFIG_LOG_EXTDICT_VERIFY_CRC */

	dict.region_count = hdr.region_count;
	dict.build_id = hdr.build_id;
	memcpy(dict.build_str, hdr.build_str, EXTDICT_BUILD_STR_SZ);
	dict.build_str[EXTDICT_BUILD_STR_SZ] = '\0';

	/* build_id 0 means the generator had no version string ("0 = unknown"
	 * in doc/format.md); only a real hash can disagree.
	 */
	if (hdr.build_id != 0U && hdr.build_id != log_extdict_expected_build_id()) {
		mismatch = true;
	}

#ifdef CONFIG_LOG_FMT_SECTION_STRIP
	/* Same version string, different link: some region must describe the
	 * stripped section exactly as this image linked it. The format does
	 * not promise an ordering, so all regions are checked.
	 */
	{
		bool covered = false;

		for (i = 0U; i < hdr.region_count; i++) {
			if ((uintptr_t)dict.regions[i].base ==
				    (uintptr_t)_log_strings_list_start &&
			    dict.regions[i].len ==
				    (uint32_t)(_log_strings_list_end - _log_strings_list_start)) {
				covered = true;
				break;
			}
		}

		if (!covered) {
			mismatch = true;
		}
	}
#endif

	if (mismatch) {
		dict.state = LOG_EXTDICT_MISMATCH;
		return IS_ENABLED(CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH) ? -EAGAIN : 0;
	}

	dict.state = LOG_EXTDICT_READY;

	return 0;
}

int log_extdict_init(void)
{
	/* NO_DICT/READY/MISMATCH are final: a bad image does not heal and a good
	 * one is not re-read. IO_ERROR is retried, the storage may come back.
	 */
	if (dict.state != LOG_EXTDICT_UNINIT && dict.state != LOG_EXTDICT_IO_ERROR) {
		return dict.init_ret;
	}

	dict.init_ret = extdict_load();

	return dict.init_ret;
}

/* ------------------------------------------------------------------ queries */

enum log_extdict_state log_extdict_get_state(void)
{
	return dict.state;
}

bool log_extdict_addr_in_dict(uintptr_t addr)
{
	if (extdict_find_region(addr) != NULL) {
		return true;
	}

#ifdef CONFIG_LOG_FMT_SECTION_STRIP
	/* Unconditional fallback, not only before init: while the region table
	 * is missing or disagrees with this link, the log_strings range is still
	 * unmapped and must never be dereferenced.
	 */
	if (addr >= (uintptr_t)_log_strings_list_start && addr < (uintptr_t)_log_strings_list_end) {
		return true;
	}
#endif

	return false;
}

int log_extdict_get_str(uintptr_t addr, char *buf, size_t buflen)
{
	const struct extdict_region *r;
	uint32_t off;
	size_t max;
	size_t total = 0U;
	bool complete = false;

	if (buf == NULL || buflen == 0U) {
		return -EINVAL;
	}

	/* Leave a valid empty string behind on every failing path below. */
	buf[0] = '\0';

	if (dict.state == LOG_EXTDICT_UNINIT &&
	    !(dict.panic && !IS_ENABLED(CONFIG_LOG_EXTDICT_PANIC_FETCH))) {
		/* Lazy first init only, and never from a panicking context
		 * unless the storage driver was declared panic-safe - the
		 * bring-up reads the header, the region table and (with
		 * CONFIG_LOG_EXTDICT_VERIFY_CRC) the whole payload. IO_ERROR
		 * is not retried from here either: that would hit the storage
		 * once per message; log_extdict_init() retries when the
		 * backend or the application asks for it.
		 */
		(void)log_extdict_init();
	}

	/* Every failing return below forces the caller to render a placeholder,
	 * which is what struct log_extdict_stats documents that counter to be.
	 * Backends must not count those again.
	 */
	if (!log_extdict_addr_in_dict(addr)) {
		size_t len;

		if (addr == 0U) {
			/* Corrupt package - never dereference NULL. */
			stats.placeholders++;
			return -EAGAIN;
		}

		len = strnlen((const char *)addr, buflen - 1U);
		memcpy(buf, (const char *)addr, len);
		buf[len] = '\0';

		return (int)len;
	}

	if (!extdict_serving()) {
		stats.placeholders++;
		return -EAGAIN;
	}

	if (extdict_cache_get(addr, buf, buflen, &total)) {
		stats.cache_hits++;
		return (int)total;
	}

	if (dict.panic && !IS_ENABLED(CONFIG_LOG_EXTDICT_PANIC_FETCH)) {
		stats.placeholders++;
		return -EAGAIN;
	}

	r = extdict_find_region(addr);
	if (r == NULL) {
		/* Inside the stripped log_strings range, outside the image. */
		stats.placeholders++;
		return -EAGAIN;
	}

	off = (uint32_t)(addr - (uintptr_t)r->base);
	max = MIN((size_t)(r->len - off), buflen - 1U);

	while (total < max) {
		size_t n = MIN(sizeof(extdict_rd_buf), max - total);
		size_t i;

		if (extdict_io_read(r->file_off + off + (uint32_t)total, extdict_rd_buf, n) != 0) {
			stats.io_errors++;
			stats.placeholders++;
			buf[total] = '\0';
			return -EIO;
		}

		for (i = 0U; i < n; i++) {
			if (extdict_rd_buf[i] == '\0') {
				break;
			}

			buf[total + i] = (char)extdict_rd_buf[i];
		}

		total += i;

		if (i < n) {
			complete = true;
			break;
		}
	}

	buf[total] = '\0';
	stats.fetches++;

	/* A string cut short by buflen or by the region end is not cacheable. */
	if (complete) {
		extdict_cache_put(addr, buf, total);
	}

	return (int)total;
}

void log_extdict_panic(void)
{
	dict.panic = true;
}

const struct log_extdict_stats *log_extdict_get_stats(void)
{
	return &stats;
}

uint64_t log_extdict_build_id(void)
{
	return dict.build_id;
}

const char *log_extdict_build_str(void)
{
	return dict.build_str;
}

uint64_t log_extdict_expected_build_id(void)
{
	/* BUILD_VERSION is an unquoted token in the generated zephyr/version.h;
	 * extdictgen.py hashes the same characters out of that header.
	 */
	static uint64_t expected;

	if (expected == 0U) {
		expected = extdict_fnv1a64(STRINGIFY(BUILD_VERSION));
	}

	return expected;
}
