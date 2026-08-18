/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Image-validation scenarios: one verdict per test binary.
 *
 * log_extdict_init() latches NO_DICT, READY and MISMATCH - a bad image does
 * not heal and a good one is not re-read - so a single binary can observe
 * exactly one of them. This file is therefore compiled once per scenario with
 * -DEXTDICT_CASE=<NAME> selecting which corruption is applied to the
 * reference image from extdict_image.c; testcase.yaml lists one twister
 * scenario per case. The assertions are shared: every case states the verdict
 * it expects and every case is checked against the same contract.
 *
 * The bar for a rejected image is not only "state is NO_DICT": lookups must
 * keep working for addresses the firmware can read itself, the reader must
 * never be asked for bytes outside the image it declared, and the verdict
 * must survive a second log_extdict_init().
 */

#include <errno.h>
#include <string.h>

#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>
#include <zephyr/ztest.h>

#include <zephyr_extdict/log_extdict.h>

#include "extdict_image.h"
#include "log_extdict_internal.h"

/* ---------------------------------------------------------------- scenarios */

#define CASE_KIND_NO_DICT  0
#define CASE_KIND_READY    1
#define CASE_KIND_MISMATCH 2

#define EXTDICT_CASE_VALID                   1
#define EXTDICT_CASE_BAD_MAGIC               2
#define EXTDICT_CASE_BAD_VERSION             3
#define EXTDICT_CASE_BAD_HEADER_LEN          4
#define EXTDICT_CASE_BIG_ENDIAN_FLAG         5
#define EXTDICT_CASE_UNKNOWN_FLAGS           6
#define EXTDICT_CASE_TOO_MANY_REGIONS        7
#define EXTDICT_CASE_EMPTY                   8
#define EXTDICT_CASE_SHORT_IMAGE             9
#define EXTDICT_CASE_TRUNCATED_TABLE         10
#define EXTDICT_CASE_REGION_LEN_ZERO         11
#define EXTDICT_CASE_REGION_OFF_BELOW_HEADER 12
#define EXTDICT_CASE_REGION_PAST_IMAGE       13
#define EXTDICT_CASE_REGION_ADDR_WRAP        14
#define EXTDICT_CASE_REGION_ADDR_TOP         15
#define EXTDICT_CASE_PAYLOAD_LEN_MISMATCH    16
#define EXTDICT_CASE_BAD_CRC                 17
#define EXTDICT_CASE_BAD_CRC_FLAG_CLEAR      18
#define EXTDICT_CASE_BUILD_ID_ZERO           19
#define EXTDICT_CASE_BUILD_ID_MISMATCH       20

#ifndef EXTDICT_CASE
#error "build this suite with -DEXTDICT_CASE=<NAME>, see testcase.yaml"
#endif

/* The build id a mismatching image claims: derived from the real one so that
 * it is guaranteed to differ from it and to be non-zero (0 means "unknown").
 */
#define CASE_FOREIGN_BUILD_ID (extdict_test_build_id() ^ 0xa5a5a5a5a5a5a5a5ULL)
#define CASE_FOREIGN_BUILD_STR "v0.0.0-other-build"

#if EXTDICT_CASE == EXTDICT_CASE_VALID

/* Control case: the very same image every other case starts from, read
 * through a custom reader instead of the flash map. Also the proof that the
 * trailing padding, the non-zero reserved fields and the non-zero region
 * reserved word are all ignored.
 */
#define CASE_DESC "unmodified reference image"
#define CASE_KIND CASE_KIND_READY
static void case_mutate(void)
{
}

#elif EXTDICT_CASE == EXTDICT_CASE_BAD_MAGIC

/* An unprovisioned partition reads as 0xff and must look like "no
 * dictionary", not like a working one.
 */
#define CASE_DESC "magic is not 'ZXD1'"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	extdict_test_hdr()->magic[3] = '2';
}

#elif EXTDICT_CASE == EXTDICT_CASE_BAD_VERSION

/* doc/format.md: readers must reject a version they do not know. */
#define CASE_DESC "version 2 is from the future"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	extdict_test_hdr()->version = EXTDICT_VERSION + 1U;
}

#elif EXTDICT_CASE == EXTDICT_CASE_BAD_HEADER_LEN

/* header_len is how a reader finds the region table; a v1 image that does not
 * say 64 is not a v1 image.
 */
#define CASE_DESC "header_len is not 64"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	/* The region table is duplicated where the new header_len points, so
	 * a reader that took header_len at face value would find a perfectly
	 * good image. Only the version-1 layout itself is violated.
	 */
	memcpy(&extdict_test_image[EXTDICT_TEST_ALT_HEADER_LEN], extdict_test_reg(),
	       sizeof(struct extdict_region));
	extdict_test_hdr()->header_len = EXTDICT_TEST_ALT_HEADER_LEN;
}

#elif EXTDICT_CASE == EXTDICT_CASE_BIG_ENDIAN_FLAG

/* An image generated for a big-endian target: every multi-byte field would
 * have to be byte-swapped, so it must be refused rather than misread.
 */
#define CASE_DESC "endianness flag disagrees with the target"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	extdict_test_hdr()->flags |= EXTDICT_FLAG_BIG_ENDIAN;
}

#elif EXTDICT_CASE == EXTDICT_CASE_UNKNOWN_FLAGS

/* The other side of the same contract: flag bits this version does not know
 * are reserved for future optional features and must be ignored, not refused.
 */
#define CASE_DESC "unknown flag bits are ignored"
#define CASE_KIND CASE_KIND_READY
static void case_mutate(void)
{
	extdict_test_hdr()->flags |= 0x80000004U;
}

#elif EXTDICT_CASE == EXTDICT_CASE_TOO_MANY_REGIONS

/* More regions than the region table this build can hold: the count has to be
 * rejected before anything is read into the fixed-size array.
 */
#define CASE_DESC "region_count exceeds CONFIG_LOG_EXTDICT_MAX_REGIONS"
#define CASE_KIND CASE_KIND_NO_DICT
BUILD_ASSERT(CONFIG_LOG_EXTDICT_MAX_REGIONS < 255, "region_count is a uint8_t");
static void case_mutate(void)
{
	extdict_test_hdr()->region_count = CONFIG_LOG_EXTDICT_MAX_REGIONS + 1;
}

#elif EXTDICT_CASE == EXTDICT_CASE_EMPTY

/* region_count 0 is a legal image, not a corrupt one: extdictgen.py --allow-empty
 * emits it for builds whose linker keeps log_strings in rodata. Every lookup
 * then falls through to the direct-read path.
 */
#define CASE_DESC "empty image (region_count 0) is valid"
#define CASE_KIND CASE_KIND_READY
#define CASE_IN_DICT 0
static void case_mutate(void)
{
	struct extdict_hdr *hdr = extdict_test_hdr();

	hdr->region_count = 0;
	hdr->payload_len = 0;
	hdr->payload_crc32 = 0; /* CRC of nothing, in region-table order */
}

#elif EXTDICT_CASE == EXTDICT_CASE_SHORT_IMAGE

/* A partition smaller than the header cannot hold one; the reader must not be
 * asked for those bytes at all.
 */
#define CASE_DESC "image shorter than the header"
#define CASE_KIND CASE_KIND_NO_DICT
#define CASE_IMG_SIZE (EXTDICT_HEADER_LEN - 1U)
#define CASE_EXPECT_READS 0
static void case_mutate(void)
{
}

#elif EXTDICT_CASE == EXTDICT_CASE_TRUNCATED_TABLE

/* The header fits but the region table it announces does not. */
#define CASE_DESC "region table runs past the end of the image"
#define CASE_KIND CASE_KIND_NO_DICT
#define CASE_IMG_SIZE (EXTDICT_HEADER_LEN + 8U)
static void case_mutate(void)
{
}

#elif EXTDICT_CASE == EXTDICT_CASE_REGION_LEN_ZERO

#define CASE_DESC "region length 0"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	/* payload_len and the CRC are made to agree with the empty region, so
	 * len == 0 is the only thing left to object to.
	 */
	extdict_test_reg()->len = 0U;
	extdict_test_hdr()->payload_len = 0U;
	extdict_test_hdr()->payload_crc32 = 0U;
}

#elif EXTDICT_CASE == EXTDICT_CASE_REGION_OFF_BELOW_HEADER

/* A payload that starts inside the header would make lookups return header
 * bytes.
 */
#define CASE_DESC "region file_off below header_len"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	extdict_test_reg()->file_off = EXTDICT_HEADER_LEN - 1U;
	/* Everything else about the moved region is consistent. */
	extdict_test_image_fix_crc();
}

#elif EXTDICT_CASE == EXTDICT_CASE_REGION_PAST_IMAGE

/* file_off + len past the end: every fetch from the tail of this region would
 * read outside the image.
 */
#define CASE_DESC "region extends past the end of the image"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	/* One byte of overhang, with the region length, payload_len and the
	 * CRC all still agreeing: only file_off + len is out of bounds. The
	 * CRC is computed from the array's slack, which the reader refuses to
	 * serve - a core that skipped the bounds check would be caught reading
	 * outside the image rather than returning wrong bytes.
	 */
	extdict_test_reg()->file_off = EXTDICT_TEST_IMG_SIZE - EXTDICT_TEST_REGION_LEN + 1U;
	extdict_test_image_fix_crc();
}

#elif EXTDICT_CASE == EXTDICT_CASE_REGION_ADDR_WRAP

/* base + len must not leave the 32-bit address space: one byte past the top
 * is one byte too far.
 */
#define CASE_DESC "region base + len wraps past 32 bits"
#define CASE_KIND CASE_KIND_NO_DICT
#define CASE_REGION_BASE (0xffffffffU - EXTDICT_TEST_REGION_LEN + 2U)
static void case_mutate(void)
{
	extdict_test_reg()->base = CASE_REGION_BASE;
}

#elif EXTDICT_CASE == EXTDICT_CASE_REGION_ADDR_TOP

/* The inclusive end of that same boundary: a region whose last byte is the
 * last addressable byte is legal and must still resolve.
 */
#define CASE_DESC "region ending exactly at the top of the address space"
#define CASE_KIND CASE_KIND_READY
#define CASE_REGION_BASE (0xffffffffU - EXTDICT_TEST_REGION_LEN + 1U)
static void case_mutate(void)
{
	extdict_test_reg()->base = CASE_REGION_BASE;
}

#elif EXTDICT_CASE == EXTDICT_CASE_PAYLOAD_LEN_MISMATCH

/* payload_len must equal the summed region lengths; a disagreement means the
 * header and the region table describe different images.
 */
#define CASE_DESC "payload_len disagrees with the summed region lengths"
#define CASE_KIND CASE_KIND_NO_DICT
static void case_mutate(void)
{
	extdict_test_hdr()->payload_len = EXTDICT_TEST_REGION_LEN + 1U;
}

#elif EXTDICT_CASE == EXTDICT_CASE_BAD_CRC

/* A payload that does not match its CRC. The verdict is what
 * CONFIG_LOG_EXTDICT_VERIFY_CRC buys: without it the corruption is invisible
 * and the image is served, which is exactly the trade-off the option makes.
 */
#define CASE_DESC "payload_crc32 does not match the payload"
#ifdef CONFIG_LOG_EXTDICT_VERIFY_CRC
#define CASE_KIND CASE_KIND_NO_DICT
#else
#define CASE_KIND CASE_KIND_READY
#endif
static void case_mutate(void)
{
	extdict_test_hdr()->payload_crc32 ^= 0xffffffffU;
}

#elif EXTDICT_CASE == EXTDICT_CASE_BAD_CRC_FLAG_CLEAR

/* Same corrupt CRC, but the header says the field is not valid: bit 1 gates
 * the check, so the image must be accepted even with VERIFY_CRC enabled.
 */
#define CASE_DESC "payload_crc32 is wrong but flagged invalid"
#define CASE_KIND CASE_KIND_READY
static void case_mutate(void)
{
	struct extdict_hdr *hdr = extdict_test_hdr();

	hdr->payload_crc32 ^= 0xffffffffU;
	hdr->flags &= ~(uint32_t)EXTDICT_FLAG_HAS_CRC;
}

#elif EXTDICT_CASE == EXTDICT_CASE_BUILD_ID_ZERO

/* doc/format.md: build_id 0 means "unknown", which is not a disagreement.
 * The image must be served, and reported as build id 0.
 */
#define CASE_DESC "build_id 0 means unknown, not mismatched"
#define CASE_KIND CASE_KIND_READY
#define CASE_BUILD_ID 0ULL
static void case_mutate(void)
{
	extdict_test_hdr()->build_id = 0U;
}

#elif EXTDICT_CASE == EXTDICT_CASE_BUILD_ID_MISMATCH

/* A dictionary from a different build. Whether it is served anyway is
 * CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH's decision; the state is MISMATCH
 * either way.
 */
#define CASE_DESC "build_id is from a different build"
#define CASE_KIND CASE_KIND_MISMATCH
#define CASE_BUILD_ID CASE_FOREIGN_BUILD_ID
static void case_mutate(void)
{
	struct extdict_hdr *hdr = extdict_test_hdr();

	hdr->build_id = CASE_FOREIGN_BUILD_ID;
	memset(hdr->build_str, 0, sizeof(hdr->build_str));
	memcpy(hdr->build_str, CASE_FOREIGN_BUILD_STR, sizeof(CASE_FOREIGN_BUILD_STR) - 1U);
}

#else
#error "unknown EXTDICT_CASE"
#endif

/* ----------------------------------------------------------------- defaults */

#ifndef CASE_IMG_SIZE
#define CASE_IMG_SIZE EXTDICT_TEST_IMG_SIZE
#endif

/* Whether the core ends up with a region table covering the lookup address. */
#ifndef CASE_IN_DICT
#if CASE_KIND == CASE_KIND_NO_DICT
#define CASE_IN_DICT 0
#else
#define CASE_IN_DICT 1
#endif
#endif

#ifndef CASE_BUILD_ID
#if CASE_KIND == CASE_KIND_NO_DICT
#define CASE_BUILD_ID 0ULL
#else
#define CASE_BUILD_ID extdict_test_build_id()
#endif
#endif

#if CASE_KIND == CASE_KIND_NO_DICT
#define CASE_STATE LOG_EXTDICT_NO_DICT
#elif CASE_KIND == CASE_KIND_READY
#define CASE_STATE LOG_EXTDICT_READY
#else
#define CASE_STATE LOG_EXTDICT_MISMATCH
#endif

/* MISMATCH is the one verdict whose serving behaviour is a Kconfig decision. */
static inline bool case_serves(void)
{
#if CASE_KIND == CASE_KIND_MISMATCH
	return !IS_ENABLED(CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH);
#else
	return CASE_IN_DICT != 0;
#endif
}

static inline int case_expected_init_rc(void)
{
#if CASE_KIND == CASE_KIND_MISMATCH
	return IS_ENABLED(CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH) ? -EAGAIN : 0;
#else
	return 0;
#endif
}

/* The address the lookup tests use. A rejected image leaves no regions
 * behind, so the lookup degrades to a direct read and the address has to be
 * readable memory - the mirror, never a synthetic base.
 */
static inline uintptr_t case_lookup_base(void)
{
#if CASE_KIND != CASE_KIND_NO_DICT && defined(CASE_REGION_BASE)
	return (uintptr_t)CASE_REGION_BASE;
#else
	return (uintptr_t)extdict_test_mirror;
#endif
}

/* ------------------------------------------------------------------- fixture */

static struct extdict_test_reader reader;

static struct {
	enum log_extdict_state state_before_init;
	int rc_set_io;
	int rc_init;
	enum log_extdict_state state;
	int rc_reinit;
	enum log_extdict_state state_after_reinit;
	uint32_t reads_after_init;
} obs;

static void *image_setup(void)
{
	extdict_test_image_build();
	case_mutate();
	extdict_test_reader_init(&reader, extdict_test_image, CASE_IMG_SIZE);

	obs.state_before_init = log_extdict_get_state();
	obs.rc_set_io = log_extdict_set_io(&reader.io);
	obs.rc_init = log_extdict_init();
	obs.state = log_extdict_get_state();
	obs.reads_after_init = reader.reads;

	/* NO_DICT/READY/MISMATCH are final by contract. */
	obs.rc_reinit = log_extdict_init();
	obs.state_after_reinit = log_extdict_get_state();

	return NULL;
}

ZTEST_SUITE(extdict_image, NULL, image_setup, NULL, NULL, NULL);

ZTEST(extdict_image, test_verdict)
{
	zassert_equal(obs.state_before_init, LOG_EXTDICT_UNINIT,
		      "the core initialized itself before the test installed a reader");
	zassert_ok(obs.rc_set_io, "log_extdict_set_io() rejected the reader (%d)", obs.rc_set_io);

	zassert_equal(obs.state, CASE_STATE, CASE_DESC ": state %d, expected %d", (int)obs.state,
		      (int)CASE_STATE);

#if CASE_KIND == CASE_KIND_NO_DICT
	zassert_true(obs.rc_init < 0, CASE_DESC ": init returned %d, expected an errno",
		     obs.rc_init);
#else
	zassert_equal(obs.rc_init, case_expected_init_rc(), CASE_DESC ": init returned %d",
		      obs.rc_init);
#endif
}

ZTEST(extdict_image, test_verdict_is_final)
{
	zassert_equal(obs.state_after_reinit, obs.state, "a second init changed the state");
	zassert_equal(obs.rc_reinit, obs.rc_init,
		      "a second init returned %d after the first returned %d", obs.rc_reinit,
		      obs.rc_init);

	/* A settled dictionary refuses a new reader; only UNINIT and IO_ERROR
	 * accept one (see the io scenario).
	 */
	zassert_equal(log_extdict_set_io(&reader.io), -EALREADY,
		      "a settled core accepted a new reader");
}

ZTEST(extdict_image, test_reader_was_never_asked_out_of_bounds)
{
	zassert_equal(reader.oob, 0U, "%u reads past the declared image size of %u bytes",
		      reader.oob, (unsigned int)CASE_IMG_SIZE);
#ifdef CASE_EXPECT_READS
	zassert_equal(obs.reads_after_init, (uint32_t)CASE_EXPECT_READS,
		      "init took %u storage reads, expected %u", obs.reads_after_init,
		      (unsigned int)CASE_EXPECT_READS);
#endif
}

ZTEST(extdict_image, test_addr_in_dict)
{
	static const char ram_str[] = "an ordinary firmware string";

	zassert_equal(log_extdict_addr_in_dict(case_lookup_base()), CASE_IN_DICT != 0,
		      CASE_DESC ": addr_in_dict() disagrees with the loaded region table");
	zassert_false(log_extdict_addr_in_dict((uintptr_t)ram_str),
		      "a firmware address must not land in a dictionary region");
	zassert_false(log_extdict_addr_in_dict(0U), "the null address is never in the dictionary");
}

ZTEST(extdict_image, test_lookup_outcome)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	uintptr_t addr = case_lookup_base() + EXTDICT_TEST_OFF_ALPHA;
	uint32_t placeholders = stats->placeholders;
	char buf[64];
	int len;

	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(addr, buf, sizeof(buf) - 1U);

	if (!case_serves()) {
#if CASE_IN_DICT
		/* Served from neither storage nor memory: the address belongs
		 * to the dictionary, so it must not be dereferenced.
		 */
		zassert_equal(len, -EAGAIN, CASE_DESC ": lookup returned %d, expected -EAGAIN",
			      len);
		zassert_equal(buf[0], '\0', "the buffer must hold a valid empty string");
		zassert_equal(stats->placeholders, placeholders + 1U,
			      "a refused lookup must count as a placeholder");
#else
		/* No region covers it any more, so it is an ordinary readable
		 * address again and the core must fall back to reading it.
		 */
		zassert_equal(len, (int)strlen(EXTDICT_TEST_MEMORY_ALPHA),
			      CASE_DESC ": degraded lookup returned %d", len);
		zassert_str_equal(buf, EXTDICT_TEST_MEMORY_ALPHA,
				  "a degraded lookup must read the address directly");
		zassert_equal(stats->placeholders, placeholders,
			      "a direct read is not a placeholder");
#endif
	} else {
		zassert_equal(len, (int)strlen(EXTDICT_TEST_STORAGE_ALPHA),
			      CASE_DESC ": lookup returned %d", len);
		zassert_str_equal(buf, EXTDICT_TEST_STORAGE_ALPHA,
				  "the string must come from storage, not from the address");
	}

	zassert_equal(buf[sizeof(buf) - 1U], 'X', "wrote past buflen");
	zassert_equal(reader.oob, 0U, "the lookup read outside the image");
}

ZTEST(extdict_image, test_build_identity)
{
	uint64_t id = log_extdict_build_id();

	zassert_equal(log_extdict_expected_build_id(), extdict_test_build_id(),
		      "the firmware's own build id must be FNV-1a-64 of STRINGIFY(BUILD_VERSION)");
	zassert_equal(id, (uint64_t)(CASE_BUILD_ID), CASE_DESC ": reported build id 0x%08x%08x",
		      (unsigned int)(id >> 32), (unsigned int)id);

#if CASE_KIND == CASE_KIND_NO_DICT
	zassert_str_equal(log_extdict_build_str(), "",
			  "a rejected image must not leave a build string behind");
#else
	{
		char expect[EXTDICT_BUILD_STR_SZ + 1];

		memcpy(expect, extdict_test_hdr()->build_str, EXTDICT_BUILD_STR_SZ);
		expect[EXTDICT_BUILD_STR_SZ] = '\0';
		zassert_str_equal(log_extdict_build_str(), expect, "header build_str not reported");
	}
#endif
}

ZTEST(extdict_image, test_argument_guards)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	uint32_t placeholders;
	char buf[16];

	zassert_equal(log_extdict_get_str((uintptr_t)extdict_test_mirror, NULL, sizeof(buf)),
		      -EINVAL, "a NULL buffer must be refused");
	zassert_equal(log_extdict_get_str((uintptr_t)extdict_test_mirror, buf, 0U), -EINVAL,
		      "a zero-length buffer must be refused");

	/* A corrupt package can carry a null format-string pointer; it must
	 * never be dereferenced, and it is a placeholder, not an argument bug.
	 */
	placeholders = stats->placeholders;
	memset(buf, 'X', sizeof(buf));
	zassert_equal(log_extdict_get_str(0U, buf, sizeof(buf)), -EAGAIN,
		      "the null address must be refused");
	zassert_equal(buf[0], '\0', "the buffer must hold a valid empty string");
	zassert_equal(stats->placeholders, placeholders + 1U,
		      "a null address must count as a placeholder");
}
