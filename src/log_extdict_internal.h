/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

#ifndef ZEPHYR_EXTDICT_INTERNAL_H_
#define ZEPHYR_EXTDICT_INTERNAL_H_

#include <stdint.h>

/* Image layout - keep byte-compatible with doc/format.md and
 * scripts/extdictgen.py.
 */
#define EXTDICT_MAGIC0       'Z'
#define EXTDICT_MAGIC1       'X'
#define EXTDICT_MAGIC2       'D'
#define EXTDICT_MAGIC3       '1'
#define EXTDICT_VERSION      1
#define EXTDICT_HEADER_LEN   64
#define EXTDICT_BUILD_STR_SZ 24

#define EXTDICT_FLAG_BIG_ENDIAN 0x1
#define EXTDICT_FLAG_HAS_CRC    0x2

struct extdict_hdr {
	uint8_t  magic[4];
	uint16_t version;
	uint16_t header_len;
	uint32_t flags;
	uint64_t build_id;
	uint32_t payload_crc32;
	uint32_t payload_len;
	uint8_t  region_count;
	uint8_t  reserved0[3];
	char     build_str[EXTDICT_BUILD_STR_SZ];
	uint8_t  reserved1[8];
} __packed;

struct extdict_region {
	uint32_t base;
	uint32_t len;
	uint32_t file_off;
	uint32_t reserved;
} __packed;

/* FNV-1a 64-bit; must match extdictgen.py. */
#define EXTDICT_FNV64_OFFSET 0xcbf29ce484222325ULL
#define EXTDICT_FNV64_PRIME  0x00000100000001b3ULL

static inline uint64_t extdict_fnv1a64(const char *s)
{
	uint64_t h = EXTDICT_FNV64_OFFSET;

	while (*s != '\0') {
		h ^= (uint8_t)*s++;
		h *= EXTDICT_FNV64_PRIME;
	}

	return h;
}

#endif /* ZEPHYR_EXTDICT_INTERNAL_H_ */
