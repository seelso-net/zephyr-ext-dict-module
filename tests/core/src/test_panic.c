/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Panic-mode scenario.
 *
 * log_extdict_panic() is a one-way switch, so it cannot share a binary with
 * tests that expect normal operation - hence its own scenario. The point of
 * the mode is that the panicking context may not be able to talk to the
 * storage driver at all: unless CONFIG_LOG_EXTDICT_PANIC_FETCH says the
 * driver can complete a read with interrupts disabled, a dictionary lookup
 * must be answered from the RAM cache or not at all.
 *
 * "Not at all" is the interesting half, and it is asserted by counting: after
 * the switch the reader is marked forbidden, and every call it still receives
 * is recorded and fails the test. The same file covers the PANIC_FETCH=y
 * scenario, where the opposite is required - the fetch must still happen.
 */

#include <errno.h>
#include <string.h>

#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>
#include <zephyr/ztest.h>

#include <zephyr_extdict/log_extdict.h>

#include "extdict_image.h"
#include "log_extdict_internal.h"

BUILD_ASSERT(CONFIG_LOG_EXTDICT_CACHE_SLOTS > 0,
	     "panic mode without a cache has nothing left to serve from");

#define PANIC_FETCHES IS_ENABLED(CONFIG_LOG_EXTDICT_PANIC_FETCH)

static const char ram_str[] = "a string the firmware can read directly";

static struct extdict_test_reader reader;

static struct {
	int rc_set_io;
	int rc_init;
	enum log_extdict_state state_ready;
	int warm_len;
	uint32_t reads_before_panic;

	enum log_extdict_state state_after_panic;
	int cached_len;
	char cached[64];
	uint32_t cache_hits_delta;

	int miss_rc;
	char miss[64];
	uint32_t placeholders_delta;

	int passthrough_len;

	uint32_t reads_after_panic;
	uint32_t forbidden;
	uint32_t oob;
} obs;

static void *panic_setup(void)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	uintptr_t base = (uintptr_t)extdict_test_mirror;
	uint32_t mark;
	char buf[64];

	extdict_test_image_build();
	extdict_test_reader_init(&reader, extdict_test_image, EXTDICT_TEST_IMG_SIZE);

	obs.rc_set_io = log_extdict_set_io(&reader.io);
	obs.rc_init = log_extdict_init();
	obs.state_ready = log_extdict_get_state();

	/* Warm exactly one slot: alpha is cached from here on, bravo is not. */
	obs.warm_len = log_extdict_get_str(base + EXTDICT_TEST_OFF_ALPHA, buf, sizeof(buf));
	obs.reads_before_panic = reader.reads;

	log_extdict_panic();
	obs.state_after_panic = log_extdict_get_state();

	/* Without PANIC_FETCH the storage must not be touched again at all. */
	reader.forbid = !PANIC_FETCHES;

	mark = stats->cache_hits;
	obs.cached_len = log_extdict_get_str(base + EXTDICT_TEST_OFF_ALPHA, obs.cached,
					     sizeof(obs.cached));
	obs.cache_hits_delta = stats->cache_hits - mark;

	mark = stats->placeholders;
	memset(obs.miss, 'X', sizeof(obs.miss));
	obs.miss_rc = log_extdict_get_str(base + EXTDICT_TEST_OFF_BRAVO, obs.miss,
					  sizeof(obs.miss));
	obs.placeholders_delta = stats->placeholders - mark;

	/* A firmware address is readable in a panicking context too. */
	obs.passthrough_len = log_extdict_get_str((uintptr_t)ram_str, buf, sizeof(buf));

	obs.reads_after_panic = reader.reads;
	obs.forbidden = reader.forbidden;
	obs.oob = reader.oob;

	return NULL;
}

ZTEST_SUITE(extdict_panic, NULL, panic_setup, NULL, NULL, NULL);

ZTEST(extdict_panic, test_panic_does_not_change_the_state)
{
	zassert_ok(obs.rc_set_io, "reader refused (%d)", obs.rc_set_io);
	zassert_ok(obs.rc_init, "init failed (%d)", obs.rc_init);
	zassert_equal(obs.state_ready, LOG_EXTDICT_READY, "state %d", (int)obs.state_ready);
	zassert_equal(obs.warm_len, (int)strlen(EXTDICT_TEST_STORAGE_ALPHA),
		      "warming the cache failed (%d)", obs.warm_len);
	zassert_equal(obs.state_after_panic, LOG_EXTDICT_READY,
		      "log_extdict_panic() changed the state to %d", (int)obs.state_after_panic);
	zassert_equal(obs.oob, 0U, "read outside the image");
}

ZTEST(extdict_panic, test_cached_string_is_still_served)
{
	zassert_equal(obs.cached_len, (int)strlen(EXTDICT_TEST_STORAGE_ALPHA),
		      "a cached string stopped resolving in panic mode (%d)", obs.cached_len);
	zassert_str_equal(obs.cached, EXTDICT_TEST_STORAGE_ALPHA,
			  "the string must come from the cache, not from the address");
	zassert_equal(obs.cache_hits_delta, 1U, "%u cache hits counted, expected 1",
		      obs.cache_hits_delta);
}

ZTEST(extdict_panic, test_uncached_lookup_respects_panic_fetch)
{
	if (PANIC_FETCHES) {
		zassert_equal(obs.miss_rc, (int)strlen(EXTDICT_TEST_STORAGE_BRAVO),
			      "CONFIG_LOG_EXTDICT_PANIC_FETCH did not fetch (%d)", obs.miss_rc);
		zassert_str_equal(obs.miss, EXTDICT_TEST_STORAGE_BRAVO, "wrong string fetched");
		zassert_true(obs.reads_after_panic > obs.reads_before_panic,
			     "the fetch never reached the storage");
	} else {
		zassert_equal(obs.miss_rc, -EAGAIN,
			      "an uncached lookup returned %d, expected -EAGAIN", obs.miss_rc);
		zassert_equal(obs.miss[0], '\0', "the buffer must hold a valid empty string");
		zassert_equal(obs.placeholders_delta, 1U, "%u placeholders counted, expected 1",
			      obs.placeholders_delta);
	}
}

ZTEST(extdict_panic, test_storage_is_untouched_without_panic_fetch)
{
	if (PANIC_FETCHES) {
		ztest_test_skip();
	}

	zassert_equal(obs.forbidden, 0U,
		      "the storage was read %u times after log_extdict_panic()", obs.forbidden);
	zassert_equal(obs.reads_after_panic, obs.reads_before_panic,
		      "the read count moved from %u to %u after log_extdict_panic()",
		      obs.reads_before_panic, obs.reads_after_panic);
}

ZTEST(extdict_panic, test_direct_reads_still_work_in_panic_mode)
{
	zassert_equal(obs.passthrough_len, (int)strlen(ram_str),
		      "a readable address stopped resolving in panic mode (%d)",
		      obs.passthrough_len);
}
