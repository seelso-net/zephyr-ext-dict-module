/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief On-device external-flash dictionary for Zephyr dictionary logging.
 *
 * The dictionary image (see doc/format.md) holds the byte-exact contents of
 * the log_strings section that CONFIG_LOG_FMT_SECTION_STRIP removed from the
 * firmware image. This core resolves a link-time string address to the string
 * bytes with a direct offset read - no in-RAM index.
 *
 * Threading: all functions are expected to be called from a single context
 * (the logging thread). They are not reentrant.
 */

#ifndef ZEPHYR_EXTDICT_LOG_EXTDICT_H_
#define ZEPHYR_EXTDICT_LOG_EXTDICT_H_

#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

/** @brief State of the dictionary core. */
enum log_extdict_state {
	/** Not initialized yet (or storage not ready). */
	LOG_EXTDICT_UNINIT,
	/** Header validated, lookups are served from storage. */
	LOG_EXTDICT_READY,
	/** No/invalid dictionary found (bad magic, version, CRC, region table). */
	LOG_EXTDICT_NO_DICT,
	/** Valid dictionary from a different build.
	 *  Served anyway unless CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH.
	 */
	LOG_EXTDICT_MISMATCH,
	/** Storage read failed. */
	LOG_EXTDICT_IO_ERROR,
};

/** @brief Diagnostic counters. Not atomic; single-consumer. */
struct log_extdict_stats {
	uint32_t fetches;      /**< Strings fetched from storage. */
	uint32_t cache_hits;   /**< Lookups served from the RAM cache. */
	uint32_t io_errors;    /**< Storage read failures. */
	uint32_t placeholders; /**< Lookups that had to render a placeholder. */
};

/** @brief Custom dictionary reader (CONFIG_LOG_EXTDICT_IO_CUSTOM). */
struct log_extdict_io {
	/** Read @p len bytes at image offset @p off into @p dst. 0 on success. */
	int (*read)(void *ctx, uint32_t off, void *dst, size_t len);
	/** Total image size in bytes. */
	uint32_t size;
	/** Opaque context passed to read(). */
	void *ctx;
};

/**
 * @brief Initialize the dictionary core (idempotent).
 *
 * Opens the storage, reads and validates the header and region table.
 * Called lazily by the backend; an application only needs it to query
 * state before the first log is processed.
 *
 * @return 0 when state is READY or MISMATCH-but-serving, negative errno else.
 */
int log_extdict_init(void);

/** @brief Current state. Never blocks. */
enum log_extdict_state log_extdict_get_state(void);

/** @brief True if @p addr falls inside a dictionary region. UNINIT-safe. */
bool log_extdict_addr_in_dict(uintptr_t addr);

/**
 * @brief Resolve a string address to bytes.
 *
 * If @p addr is inside a dictionary region the string is fetched from
 * storage (through the RAM cache). Otherwise @p addr is treated as a
 * directly readable C string and copied. The result is always
 * NUL-terminated; longer strings are truncated to @p buflen - 1.
 *
 * @return String length (possibly truncated, excluding NUL) on success,
 *         -EAGAIN when the dictionary is not usable for a dict-range address,
 *         -EIO on storage errors.
 */
int log_extdict_get_str(uintptr_t addr, char *buf, size_t buflen);

/**
 * @brief Enter panic mode.
 *
 * After this call storage reads are only attempted when
 * CONFIG_LOG_EXTDICT_PANIC_FETCH is enabled; otherwise dict-range lookups
 * are served from the cache alone and miss with -EAGAIN.
 */
void log_extdict_panic(void);

/** @brief Diagnostic counters (live; never NULL). */
const struct log_extdict_stats *log_extdict_get_stats(void);

/** @brief build_id from the dictionary header (0 before READY/MISMATCH). */
uint64_t log_extdict_build_id(void);

/** @brief build_str from the dictionary header ("" before READY/MISMATCH). */
const char *log_extdict_build_str(void);

/** @brief Expected build_id computed from this firmware's version string. */
uint64_t log_extdict_expected_build_id(void);

#ifdef CONFIG_LOG_EXTDICT_IO_CUSTOM
/**
 * @brief Register the custom reader. Must happen before log_extdict_init().
 *
 * @return 0, or -EALREADY if the core already initialized.
 */
int log_extdict_set_io(const struct log_extdict_io *io);
#endif

#ifdef __cplusplus
}
#endif

#endif /* ZEPHYR_EXTDICT_LOG_EXTDICT_H_ */
