/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Unit tests for the extdict dictionary core.
 *
 * The suite builds a valid v1 dictionary image (doc/format.md) in RAM and
 * writes it to the 'log_dict_partition' of the native_sim flash simulator
 * before the core is initialized for the first time. Everything after that
 * goes through the public API only.
 *
 * The region base addresses are synthetic and are never dereferenced by the
 * tests - a core that dereferences an in-dict address instead of reading
 * storage crashes here, which is exactly the on-target failure mode of
 * CONFIG_LOG_FMT_SECTION_STRIP. For the same reason no test ever calls
 * log_extdict_get_str() with an address outside the dictionary regions
 * other than a real, readable string.
 *
 * Not covered here, on purpose: the image-validation negatives (bad magic,
 * unknown version, truncated header, CRC mismatch, build-id mismatch,
 * missing partition). log_extdict_init() latches its state on the first
 * call, so a second, deliberately corrupted image cannot be evaluated in
 * the same binary; those cases need one test binary per scenario. Panic
 * mode is left out for the same reason - log_extdict_panic() is a one-way
 * switch that would leak into every test that runs after it.
 */

#include <string.h>

#include <zephyr/kernel.h>
#include <zephyr/storage/flash_map.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/util.h>
#include <zephyr/version.h>
#include <zephyr/ztest.h>

#include <zephyr_extdict/log_extdict.h>

#include "log_extdict_internal.h"

BUILD_ASSERT(sizeof(struct extdict_hdr) == EXTDICT_HEADER_LEN);
BUILD_ASSERT(sizeof(struct extdict_region) == 16);
BUILD_ASSERT(IS_ENABLED(CONFIG_LITTLE_ENDIAN),
	     "the image is built in native byte order, header flag bit0 stays clear");

#define DICT_PARTITION_ID PARTITION_ID(log_dict_partition)

/* Synthetic link-time addresses of the two dictionary regions. */
#define REGION0_BASE 0x20000000U
#define REGION1_BASE 0x20010000U

#define REGION0_LEN  0x100U
#define REGION1_LEN  0x10U

/* The generator aligns the first region's file offset to 256 bytes. */
#define PAYLOAD_OFF  256U
#define PAYLOAD_LEN  (REGION0_LEN + REGION1_LEN)
#define IMAGE_LEN    (PAYLOAD_OFF + PAYLOAD_LEN)

/* Region 0 contents: offset within the region -> string. */
#define OFF_HELLO   0x000U
#define OFF_FMT     0x010U
#define OFF_LONG    0x030U
#define OFF_CACHE_A 0x0a0U
#define OFF_CACHE_B 0x0b0U
#define OFF_CACHE_C 0x0c0U
#define OFF_TRUNC   0x0d0U
#define OFF_EMPTY   0x0f0U

#define HELLO_STR "hello"
#define FMT_STR   "count=%d state=%s"
/* 92 bytes: several CONFIG_LOG_EXTDICT_READ_CHUNK reads, over a cache slot. */
#define LONG_STR                                                                                   \
	"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"         \
	"0123456789ab"
#define CACHE_A_STR "cache-a"
#define CACHE_B_STR "cache-b"
#define CACHE_C_STR "cache-c"
#define TRUNC_STR   "0123456789abcdef"

BUILD_ASSERT(OFF_HELLO + sizeof(HELLO_STR) <= OFF_FMT);
BUILD_ASSERT(OFF_FMT + sizeof(FMT_STR) <= OFF_LONG);
BUILD_ASSERT(OFF_LONG + sizeof(LONG_STR) <= OFF_CACHE_A);
BUILD_ASSERT(OFF_TRUNC + sizeof(TRUNC_STR) <= OFF_EMPTY);
BUILD_ASSERT(OFF_EMPTY + 1U <= REGION0_LEN);
BUILD_ASSERT(sizeof(LONG_STR) - 1U > CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE);
BUILD_ASSERT(sizeof(CACHE_A_STR) <= CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE);

/* Region 1 contents. R1_TAIL_STR has no NUL: it ends with the region. */
#define R1_OFF_STR  0x0U
#define R1_STR      "region-one"
#define R1_TAIL_STR "TAIL"
#define R1_TAIL_LEN (sizeof(R1_TAIL_STR) - 1U)
#define R1_OFF_TAIL (REGION1_LEN - R1_TAIL_LEN)

BUILD_ASSERT(R1_OFF_STR + sizeof(R1_STR) <= R1_OFF_TAIL);

static uint8_t image[IMAGE_LEN];
static char image_build_str[EXTDICT_BUILD_STR_SZ];
static uint64_t image_build_id;
static int setup_rc;

static void put_str(uint8_t *payload, size_t off, const char *str)
{
	memcpy(&payload[off], str, strlen(str) + 1U);
}

/*
 * The image must carry this firmware's build id, otherwise the core reports
 * MISMATCH. The core's own answer is used when it has one; the documented
 * hash of STRINGIFY(BUILD_VERSION) is the fallback, so that a core which
 * only computes the id during init still gets a matching image (and the
 * mismatch, if any, is reported by test_build_identity alone).
 */
static uint64_t expected_build_id(void)
{
	uint64_t id = log_extdict_expected_build_id();

	if (id == 0U) {
		id = extdict_fnv1a64(STRINGIFY(BUILD_VERSION));
	}

	return id;
}

static void build_image(void)
{
	struct extdict_hdr *hdr = (struct extdict_hdr *)image;
	struct extdict_region *reg = (struct extdict_region *)&image[EXTDICT_HEADER_LEN];
	uint8_t *p0 = &image[PAYLOAD_OFF];
	uint8_t *p1 = p0 + REGION0_LEN;
	const char *version = STRINGIFY(BUILD_VERSION);
	uint32_t crc;

	memset(image, 0, sizeof(image));
	/* Gaps between strings stay non-NUL to catch reads that run on. */
	memset(p0, 0xff, PAYLOAD_LEN);

	put_str(p0, OFF_HELLO, HELLO_STR);
	put_str(p0, OFF_FMT, FMT_STR);
	put_str(p0, OFF_LONG, LONG_STR);
	put_str(p0, OFF_CACHE_A, CACHE_A_STR);
	put_str(p0, OFF_CACHE_B, CACHE_B_STR);
	put_str(p0, OFF_CACHE_C, CACHE_C_STR);
	put_str(p0, OFF_TRUNC, TRUNC_STR);
	put_str(p0, OFF_EMPTY, "");

	put_str(p1, R1_OFF_STR, R1_STR);
	memcpy(&p1[R1_OFF_TAIL], R1_TAIL_STR, R1_TAIL_LEN);

	memcpy(image_build_str, version, MIN(strlen(version), sizeof(image_build_str) - 1U));
	image_build_id = expected_build_id();

	hdr->magic[0] = EXTDICT_MAGIC0;
	hdr->magic[1] = EXTDICT_MAGIC1;
	hdr->magic[2] = EXTDICT_MAGIC2;
	hdr->magic[3] = EXTDICT_MAGIC3;
	hdr->version = EXTDICT_VERSION;
	hdr->header_len = EXTDICT_HEADER_LEN;
	hdr->flags = EXTDICT_FLAG_HAS_CRC;
	hdr->build_id = image_build_id;
	hdr->payload_len = PAYLOAD_LEN;
	hdr->region_count = 2;
	memcpy(hdr->build_str, image_build_str, sizeof(hdr->build_str));

	reg[0].base = REGION0_BASE;
	reg[0].len = REGION0_LEN;
	reg[0].file_off = PAYLOAD_OFF;
	reg[1].base = REGION1_BASE;
	reg[1].len = REGION1_LEN;
	reg[1].file_off = PAYLOAD_OFF + REGION0_LEN;

	/* CRC over the region payloads, in region-table order. */
	crc = crc32_ieee_update(0U, p0, REGION0_LEN);
	crc = crc32_ieee_update(crc, p1, REGION1_LEN);
	hdr->payload_crc32 = crc;
}

static int write_image(void)
{
	const struct flash_area *fa;
	int rc;

	rc = flash_area_open(DICT_PARTITION_ID, &fa);
	if (rc != 0) {
		return rc;
	}

	rc = flash_area_erase(fa, 0, fa->fa_size);
	if (rc == 0) {
		rc = flash_area_write(fa, 0, image, sizeof(image));
	}

	flash_area_close(fa);

	return rc;
}

static void *extdict_setup(void)
{
	build_image();
	setup_rc = write_image();

	return NULL;
}

static void extdict_before(void *fixture)
{
	ARG_UNUSED(fixture);

	zassert_ok(setup_rc, "writing the dictionary image failed (%d)", setup_rc);
	zassert_ok(log_extdict_init(), "log_extdict_init() failed");
}

ZTEST_SUITE(extdict_core, NULL, extdict_setup, extdict_before, NULL, NULL);

ZTEST(extdict_core, test_init_is_ready_and_idempotent)
{
	zassert_equal(log_extdict_get_state(), LOG_EXTDICT_READY, "state %d",
		      (int)log_extdict_get_state());

	zassert_ok(log_extdict_init(), "re-init must succeed");
	zassert_equal(log_extdict_get_state(), LOG_EXTDICT_READY, "state changed on re-init");
}

ZTEST(extdict_core, test_build_identity)
{
	zassert_equal(log_extdict_build_id(), image_build_id, "header build_id not reported");
	zassert_equal(log_extdict_expected_build_id(), image_build_id,
		      "firmware build id differs from the image it accepted");
	zassert_equal(log_extdict_expected_build_id(), extdict_fnv1a64(STRINGIFY(BUILD_VERSION)),
		      "expected build id must be FNV-1a-64 of STRINGIFY(BUILD_VERSION)");
	zassert_str_equal(log_extdict_build_str(), image_build_str, "header build_str not reported");
}

ZTEST(extdict_core, test_addr_in_dict)
{
	static const char ram_str[] = "a string the firmware can read directly";

	zassert_true(log_extdict_addr_in_dict(REGION0_BASE));
	zassert_true(log_extdict_addr_in_dict(REGION0_BASE + REGION0_LEN - 1U));
	zassert_true(log_extdict_addr_in_dict(REGION1_BASE));
	zassert_true(log_extdict_addr_in_dict(REGION1_BASE + REGION1_LEN - 1U));

	zassert_false(log_extdict_addr_in_dict(0U));
	zassert_false(log_extdict_addr_in_dict(REGION0_BASE - 1U));
	zassert_false(log_extdict_addr_in_dict(REGION0_BASE + REGION0_LEN));
	zassert_false(log_extdict_addr_in_dict(REGION1_BASE + REGION1_LEN));
	zassert_false(log_extdict_addr_in_dict((uintptr_t)ram_str),
		      "a firmware address must not land in a dictionary region");
}

ZTEST(extdict_core, test_fetch_short_string)
{
	char buf[64];
	int len;

	len = log_extdict_get_str(REGION0_BASE + OFF_HELLO, buf, sizeof(buf));
	zassert_equal(len, (int)strlen(HELLO_STR), "len %d", len);
	zassert_str_equal(buf, HELLO_STR);

	len = log_extdict_get_str(REGION0_BASE + OFF_FMT, buf, sizeof(buf));
	zassert_equal(len, (int)strlen(FMT_STR), "len %d", len);
	zassert_str_equal(buf, FMT_STR);
}

ZTEST(extdict_core, test_fetch_string_spanning_chunks)
{
	char buf[sizeof(LONG_STR) + 8];
	int len;

	len = log_extdict_get_str(REGION0_BASE + OFF_LONG, buf, sizeof(buf));
	zassert_equal(len, (int)strlen(LONG_STR), "len %d", len);
	zassert_str_equal(buf, LONG_STR);
}

ZTEST(extdict_core, test_fetch_truncates_to_buffer)
{
	char buf[16];
	int len;

	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(REGION0_BASE + OFF_TRUNC, buf, 8U);
	zassert_equal(len, 7, "len %d", len);
	zassert_equal(buf[7], '\0', "result not terminated");
	zassert_mem_equal(buf, TRUNC_STR, 7U);
	zassert_equal(buf[8], 'X', "wrote past buflen");

	/* Degenerate buffer: nothing but the terminator fits. */
	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(REGION0_BASE + OFF_TRUNC, buf, 1U);
	zassert_equal(len, 0, "len %d", len);
	zassert_equal(buf[0], '\0', "result not terminated");
	zassert_equal(buf[1], 'X', "wrote past buflen");
}

ZTEST(extdict_core, test_fetch_empty_string)
{
	char buf[8];
	int len;

	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(REGION0_BASE + OFF_EMPTY, buf, sizeof(buf));
	zassert_equal(len, 0, "len %d", len);
	zassert_equal(buf[0], '\0', "result not terminated");
}

ZTEST(extdict_core, test_fetch_from_second_region)
{
	char buf[32];
	int len;

	len = log_extdict_get_str(REGION1_BASE + R1_OFF_STR, buf, sizeof(buf));
	zassert_equal(len, (int)strlen(R1_STR), "len %d", len);
	zassert_str_equal(buf, R1_STR);
}

ZTEST(extdict_core, test_fetch_stops_at_region_end)
{
	char buf[32];
	int len;

	/* The last bytes of region 1 are not NUL terminated: the read must
	 * stop at the region boundary instead of running into region 0's
	 * payload or off the end of the image.
	 */
	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(REGION1_BASE + R1_OFF_TAIL, buf, sizeof(buf));
	zassert_true(len >= 0, "unterminated string rejected (%d)", len);
	zassert_true(len <= (int)R1_TAIL_LEN, "read %d bytes past the region end", len);
	zassert_mem_equal(buf, R1_TAIL_STR, (size_t)len);
	zassert_equal(buf[len], '\0', "result not terminated");
}

ZTEST(extdict_core, test_non_dict_address_passthrough)
{
	static const char ram_str[] = "not in the dictionary";
	char buf[64];
	int len;

	zassert_false(log_extdict_addr_in_dict((uintptr_t)ram_str));

	len = log_extdict_get_str((uintptr_t)ram_str, buf, sizeof(buf));
	zassert_equal(len, (int)strlen(ram_str), "len %d", len);
	zassert_str_equal(buf, ram_str);

	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str((uintptr_t)ram_str, buf, 6U);
	zassert_equal(len, 5, "len %d", len);
	zassert_equal(buf[5], '\0', "result not terminated");
	zassert_mem_equal(buf, ram_str, 5U);
	zassert_equal(buf[6], 'X', "wrote past buflen");
}

ZTEST(extdict_core, test_cache_hit_on_repeated_fetch)
{
	struct log_extdict_stats before;
	char buf[32];
	int len;

	/* Warm the slot first - the string may or may not be cached already. */
	(void)log_extdict_get_str(REGION0_BASE + OFF_CACHE_A, buf, sizeof(buf));

	before = *log_extdict_get_stats();

	len = log_extdict_get_str(REGION0_BASE + OFF_CACHE_A, buf, sizeof(buf));
	zassert_equal(len, (int)strlen(CACHE_A_STR), "len %d", len);
	zassert_str_equal(buf, CACHE_A_STR);

	zassert_equal(log_extdict_get_stats()->cache_hits, before.cache_hits + 1U,
		      "repeated fetch was not served from the cache");
	zassert_equal(log_extdict_get_stats()->fetches, before.fetches,
		      "repeated fetch went to storage");
}

static const struct {
	uint32_t off;
	const char *str;
} cache_entries[] = {
	{OFF_CACHE_A, CACHE_A_STR},
	{OFF_CACHE_B, CACHE_B_STR},
	{OFF_CACHE_C, CACHE_C_STR},
};

BUILD_ASSERT(ARRAY_SIZE(cache_entries) > CONFIG_LOG_EXTDICT_CACHE_SLOTS);

/* Fetch every cache test string once, checking the contents on the way. */
static void fetch_cache_strings(void)
{
	char buf[32];

	ARRAY_FOR_EACH(cache_entries, i) {
		int len = log_extdict_get_str(REGION0_BASE + cache_entries[i].off, buf,
					      sizeof(buf));

		zassert_equal(len, (int)strlen(cache_entries[i].str), "len %d", len);
		zassert_str_equal(buf, cache_entries[i].str, "wrong string after cache eviction");
	}
}

ZTEST(extdict_core, test_cache_evicts_beyond_capacity)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	struct log_extdict_stats before;

	/* First round populates the cache, the second one measures it: more
	 * distinct strings than slots cannot all survive, whatever the
	 * replacement policy is.
	 */
	fetch_cache_strings();
	before = *stats;
	fetch_cache_strings();

	zassert_true(stats->fetches > before.fetches,
		     "%zu strings all stayed in a %d slot cache", ARRAY_SIZE(cache_entries),
		     CONFIG_LOG_EXTDICT_CACHE_SLOTS);
	zassert_true(stats->cache_hits - before.cache_hits <= CONFIG_LOG_EXTDICT_CACHE_SLOTS,
		     "more cache hits than the cache has slots");
}

ZTEST(extdict_core, test_stats_are_sane)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	char buf[32];

	zassert_not_null(stats);
	zassert_equal(stats, log_extdict_get_stats(), "the stats block must be stable");

	(void)log_extdict_get_str(REGION0_BASE + OFF_HELLO, buf, sizeof(buf));

	zassert_true(stats->fetches > 0U, "no storage fetch was ever counted");
	zassert_equal(stats->io_errors, 0U, "%u storage read errors", stats->io_errors);
	zassert_equal(stats->placeholders, 0U, "%u placeholders on a healthy dictionary",
		      stats->placeholders);
}
