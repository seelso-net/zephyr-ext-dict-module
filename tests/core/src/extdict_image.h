/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Reference dictionary image and a RAM-backed reader for the
 *        negative-path scenarios.
 *
 * The scenarios that need a deliberately broken image cannot share a binary
 * with the happy-path suite in src/main.c: log_extdict_init() latches
 * NO_DICT/READY/MISMATCH on the first call, so one terminal verdict is all a
 * single test binary can ever observe. Each scenario therefore builds its own
 * binary (see testcase.yaml) around the helpers declared here.
 *
 * Storage is a CONFIG_LOG_EXTDICT_IO_CUSTOM reader over a byte array, which
 * makes "the image is 32 bytes long", "every read fails" and "the reader must
 * not be called at all" expressible without a flash driver.
 *
 * The region base address is the address of extdict_test_mirror[], a real RAM
 * array. On a stripped target those bytes would not exist in the firmware
 * image at all; on native_sim they do, and that is deliberate:
 *
 *   - while the core serves the dictionary, a lookup must return the
 *     *storage* text, which proves it read storage instead of dereferencing
 *     the address, and
 *   - once the core has rejected the image, the very same address is no
 *     longer "in dict", so the lookup degrades to a direct read and must
 *     return the *memory* text instead of faulting.
 *
 * Both halves of that contract are checked with the same address, which is
 * only possible because the address is backed by readable memory.
 */

#ifndef EXTDICT_TEST_IMAGE_H_
#define EXTDICT_TEST_IMAGE_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include <zephyr_extdict/log_extdict.h>

#include "log_extdict_internal.h"

/* One region is enough here: multi-region lookup is covered by src/main.c. */
#define EXTDICT_TEST_REGION_LEN  0x80U
/* The generator aligns the first region's file offset to 256 bytes. */
#define EXTDICT_TEST_PAYLOAD_OFF 256U
/* Deliberately larger than payload_off + region_len: the tail is padding,
 * which doc/format.md requires a reader to tolerate and payload_crc32 to
 * ignore. It is filled with a non-erased pattern so that a reader which
 * folded it into the CRC would disagree.
 */
#define EXTDICT_TEST_IMG_SIZE    512U
/* The array is larger than the image the reader admits to having. The slack
 * is never reachable through the reader - it exists so that a case can place
 * a region that deliberately runs off the end of the image and still let the
 * test compute the CRC that region claims. A core that honours the bounds
 * check never asks for those bytes; one that does not trips the reader's
 * out-of-bounds counter.
 */
#define EXTDICT_TEST_BUF_SIZE    (EXTDICT_TEST_IMG_SIZE + EXTDICT_TEST_REGION_LEN)
/* An alternative, equally well-formed header length that v1 still has to
 * refuse: the region table is duplicated there so that nothing but the
 * header_len value itself is wrong.
 */
#define EXTDICT_TEST_ALT_HEADER_LEN 128U

/* Offsets of the test strings inside the region. */
#define EXTDICT_TEST_OFF_ALPHA   0x00U
#define EXTDICT_TEST_OFF_BRAVO   0x20U
#define EXTDICT_TEST_OFF_CHARLIE 0x40U

/* Same offsets, different text: the storage copy is what a served lookup must
 * return, the memory copy is what a degraded lookup must fall back to. Every
 * string stays below CONFIG_LOG_EXTDICT_CACHE_SLOT_SIZE so that it is
 * cacheable - the panic scenario depends on it.
 */
#define EXTDICT_TEST_STORAGE_ALPHA   "alpha via dictionary"
#define EXTDICT_TEST_STORAGE_BRAVO   "bravo via dictionary"
#define EXTDICT_TEST_STORAGE_CHARLIE "charlie via dictionary"
#define EXTDICT_TEST_MEMORY_ALPHA    "alpha via ram"
#define EXTDICT_TEST_MEMORY_BRAVO    "bravo via ram"
#define EXTDICT_TEST_MEMORY_CHARLIE  "charlie via ram"

/** Reference image, valid for this firmware after extdict_test_image_build(). */
extern uint8_t extdict_test_image[EXTDICT_TEST_BUF_SIZE];

/** The bytes that live at the region's link-time addresses. */
extern char extdict_test_mirror[EXTDICT_TEST_REGION_LEN];

/** @brief Header of the reference image, for scenario-specific corruption. */
struct extdict_hdr *extdict_test_hdr(void);

/** @brief Region table of the reference image (one entry). */
struct extdict_region *extdict_test_reg(void);

/** @brief Build the reference image and fill the RAM mirror. */
void extdict_test_image_build(void);

/** @brief Recompute payload_crc32 over the region payloads. */
void extdict_test_image_fix_crc(void);

/** @brief FNV-1a-64 of this firmware's build version, per doc/format.md. */
uint64_t extdict_test_build_id(void);

/** @brief Reader over a byte array, with fault injection and call counting. */
struct extdict_test_reader {
	struct log_extdict_io io;
	const uint8_t *data;
	uint32_t reads;     /**< Reads that were served. */
	uint32_t bytes;     /**< Bytes handed out. */
	uint32_t denied;    /**< Reads refused because of injected failure. */
	uint32_t oob;       /**< Reads outside the declared image - must stay 0. */
	uint32_t forbidden; /**< Reads taken while @ref forbid was set. */
	uint32_t fail_after; /**< Fail from this read on (0 disables). */
	bool fail;          /**< Fail every read, as a dead device would. */
	bool forbid;        /**< Reads that must not happen are counted, not refused. */
};

/** @brief Point @p r at @p data and declare the image @p size bytes long. */
void extdict_test_reader_init(struct extdict_test_reader *r, const uint8_t *data, uint32_t size);

#endif /* EXTDICT_TEST_IMAGE_H_ */
