/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Reference dictionary image and RAM-backed reader. See extdict_image.h.
 */

#include <errno.h>
#include <string.h>

#include <zephyr/sys/crc.h>
#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>
#include <zephyr/version.h>

#include "extdict_image.h"

BUILD_ASSERT(sizeof(struct extdict_hdr) == EXTDICT_HEADER_LEN);
BUILD_ASSERT(sizeof(struct extdict_region) == 16);
BUILD_ASSERT(IS_ENABLED(CONFIG_LITTLE_ENDIAN),
	     "the image is built in native byte order, header flag bit0 stays clear");
/* A region base is a uint32_t, so the mirror's address has to fit one. That
 * holds on native_sim (32-bit); native_sim/native/64 would need a different
 * way to express "an in-dict address that is also readable memory".
 */
BUILD_ASSERT(sizeof(uintptr_t) == sizeof(uint32_t),
	     "the region base is taken from a RAM address and must fit uint32_t");
BUILD_ASSERT(EXTDICT_TEST_PAYLOAD_OFF + EXTDICT_TEST_REGION_LEN < EXTDICT_TEST_IMG_SIZE,
	     "the reference image must end in padding");
BUILD_ASSERT(EXTDICT_TEST_ALT_HEADER_LEN + sizeof(struct extdict_region) <
		     EXTDICT_TEST_PAYLOAD_OFF,
	     "the duplicate region table must fit between the header and the payload");
BUILD_ASSERT(EXTDICT_TEST_OFF_CHARLIE + sizeof(EXTDICT_TEST_STORAGE_CHARLIE) <=
		     EXTDICT_TEST_REGION_LEN,
	     "the test strings must fit the region");
BUILD_ASSERT(sizeof(EXTDICT_TEST_STORAGE_CHARLIE) - 1U < CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE,
	     "the test strings must be cacheable");
BUILD_ASSERT(sizeof(EXTDICT_TEST_STORAGE_ALPHA) - 1U > CONFIG_LOG_EXTDICT_READ_CHUNK,
	     "a fetch should need more than one storage read");

uint8_t extdict_test_image[EXTDICT_TEST_BUF_SIZE] __aligned(4);
char extdict_test_mirror[EXTDICT_TEST_REGION_LEN];

struct extdict_hdr *extdict_test_hdr(void)
{
	return (struct extdict_hdr *)extdict_test_image;
}

struct extdict_region *extdict_test_reg(void)
{
	return (struct extdict_region *)&extdict_test_image[EXTDICT_HEADER_LEN];
}

uint64_t extdict_test_build_id(void)
{
	/* doc/format.md: FNV-1a-64 over the exact bytes of BUILD_VERSION. */
	return extdict_fnv1a64(STRINGIFY(BUILD_VERSION));
}

static void put_str(void *dst, size_t off, const char *str)
{
	memcpy((uint8_t *)dst + off, str, strlen(str) + 1U);
}

void extdict_test_image_fix_crc(void)
{
	const struct extdict_region *r = extdict_test_reg();

	extdict_test_hdr()->payload_crc32 =
		crc32_ieee_update(0U, &extdict_test_image[r->file_off], r->len);
}

void extdict_test_image_build(void)
{
	struct extdict_hdr *hdr = extdict_test_hdr();
	struct extdict_region *reg = extdict_test_reg();
	uint8_t *payload = &extdict_test_image[EXTDICT_TEST_PAYLOAD_OFF];
	const char *version = STRINGIFY(BUILD_VERSION);

	/* Everything the region table does not point at is filler: a reader
	 * that takes any size from the image length instead of from
	 * payload_len/region len picks this up.
	 */
	memset(extdict_test_image, 0xa5, sizeof(extdict_test_image));
	memset(hdr, 0, sizeof(*hdr));
	/* Gaps between the storage strings stay non-NUL to catch runaway reads. */
	memset(payload, 0xff, EXTDICT_TEST_REGION_LEN);
	/* The mirror is dereferenced by degraded lookups, so its gaps are NUL:
	 * every offset in it is the start of a valid C string.
	 */
	memset(extdict_test_mirror, 0, sizeof(extdict_test_mirror));

	put_str(payload, EXTDICT_TEST_OFF_ALPHA, EXTDICT_TEST_STORAGE_ALPHA);
	put_str(payload, EXTDICT_TEST_OFF_BRAVO, EXTDICT_TEST_STORAGE_BRAVO);
	put_str(payload, EXTDICT_TEST_OFF_CHARLIE, EXTDICT_TEST_STORAGE_CHARLIE);

	put_str(extdict_test_mirror, EXTDICT_TEST_OFF_ALPHA, EXTDICT_TEST_MEMORY_ALPHA);
	put_str(extdict_test_mirror, EXTDICT_TEST_OFF_BRAVO, EXTDICT_TEST_MEMORY_BRAVO);
	put_str(extdict_test_mirror, EXTDICT_TEST_OFF_CHARLIE, EXTDICT_TEST_MEMORY_CHARLIE);

	hdr->magic[0] = EXTDICT_MAGIC0;
	hdr->magic[1] = EXTDICT_MAGIC1;
	hdr->magic[2] = EXTDICT_MAGIC2;
	hdr->magic[3] = EXTDICT_MAGIC3;
	hdr->version = EXTDICT_VERSION;
	hdr->header_len = EXTDICT_HEADER_LEN;
	hdr->flags = EXTDICT_FLAG_HAS_CRC;
	hdr->build_id = extdict_test_build_id();
	hdr->payload_len = EXTDICT_TEST_REGION_LEN;
	hdr->region_count = 1;
	memcpy(hdr->build_str, version, MIN(strlen(version), sizeof(hdr->build_str) - 1U));

	/* doc/format.md, "Versioning rules": readers must ignore reserved
	 * fields, so the reference image does not leave them zero.
	 */
	memset(hdr->reserved0, 0xaa, sizeof(hdr->reserved0));
	memset(hdr->reserved1, 0xbb, sizeof(hdr->reserved1));

	reg->base = (uint32_t)(uintptr_t)extdict_test_mirror;
	reg->len = EXTDICT_TEST_REGION_LEN;
	reg->file_off = EXTDICT_TEST_PAYLOAD_OFF;
	reg->reserved = 0xdeadbeefU;

	extdict_test_image_fix_crc();
}

static int extdict_test_read(void *ctx, uint32_t off, void *dst, size_t len)
{
	struct extdict_test_reader *r = ctx;

	if (r->forbid) {
		r->forbidden++;
	}

	if (r->fail || (r->fail_after != 0U && r->reads >= r->fail_after)) {
		r->denied++;
		return -EIO;
	}

	if ((uint64_t)off + (uint64_t)len > (uint64_t)r->io.size) {
		/* The core must bound every read by the size it was told. A
		 * non-zero count here fails the scenario's own assertions.
		 */
		r->oob++;
		return -EIO;
	}

	memcpy(dst, &r->data[off], len);
	r->reads++;
	r->bytes += (uint32_t)len;

	return 0;
}

void extdict_test_reader_init(struct extdict_test_reader *r, const uint8_t *data, uint32_t size)
{
	memset(r, 0, sizeof(*r));

	r->data = data;
	r->io.read = extdict_test_read;
	r->io.ctx = r;
	r->io.size = size;
}
