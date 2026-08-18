/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Panic before the dictionary was ever brought up.
 *
 * The lazy init inside log_extdict_get_str() reads the header, the region
 * table and - with CONFIG_LOG_EXTDICT_VERIFY_CRC - the whole payload. Doing
 * that from a panicking context is exactly what CONFIG_LOG_EXTDICT_PANIC_FETCH
 * exists to forbid, so a first lookup taken after log_extdict_panic() must not
 * bring the core up at all. An explicit log_extdict_init() from the
 * application still has to work, panic or not.
 *
 * This is a separate scenario from src/test_panic.c because the order matters:
 * there, panic follows a warm cache; here it precedes everything.
 */

#include <errno.h>
#include <string.h>

#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>
#include <zephyr/ztest.h>

#include <zephyr_extdict/log_extdict.h>

#include "extdict_image.h"
#include "log_extdict_internal.h"

BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_EXTDICT_PANIC_FETCH),
	     "this scenario is about the panic path that must not touch storage");

static struct extdict_test_reader reader;

static struct {
	int rc_set_io;
	enum log_extdict_state state_before;
	int lazy_len;
	char lazy[64];
	enum log_extdict_state state_after_lookup;
	uint32_t reads_before_init;
	uint32_t forbidden_before_init;

	int rc_init;
	enum log_extdict_state state_after_init;
	uint32_t reads_after_init;

	int miss_rc;
	char miss[64];
	uint32_t reads_after_miss;
	uint32_t forbidden_after_miss;
} obs;

static void *panic_uninit_setup(void)
{
	uintptr_t addr = (uintptr_t)extdict_test_mirror + EXTDICT_TEST_OFF_ALPHA;

	extdict_test_image_build();
	extdict_test_reader_init(&reader, extdict_test_image, EXTDICT_TEST_IMG_SIZE);

	obs.rc_set_io = log_extdict_set_io(&reader.io);
	log_extdict_panic();
	obs.state_before = log_extdict_get_state();

	/* Nothing here may reach the storage: the dictionary was never read. */
	reader.forbid = true;
	obs.lazy_len = log_extdict_get_str(addr, obs.lazy, sizeof(obs.lazy));
	obs.state_after_lookup = log_extdict_get_state();
	obs.reads_before_init = reader.reads;
	obs.forbidden_before_init = reader.forbidden;
	reader.forbid = false;

	/* An explicit init is the application's decision, and still allowed. */
	obs.rc_init = log_extdict_init();
	obs.state_after_init = log_extdict_get_state();
	obs.reads_after_init = reader.reads;

	/* Now the address is in the dictionary, the cache is empty, and panic
	 * mode has to refuse rather than read.
	 */
	reader.forbid = true;
	memset(obs.miss, 'X', sizeof(obs.miss));
	obs.miss_rc = log_extdict_get_str(addr, obs.miss, sizeof(obs.miss));
	obs.reads_after_miss = reader.reads;
	obs.forbidden_after_miss = reader.forbidden;

	return NULL;
}

ZTEST_SUITE(extdict_panic_uninit, NULL, panic_uninit_setup, NULL, NULL, NULL);

ZTEST(extdict_panic_uninit, test_lookup_does_not_initialize_in_panic_mode)
{
	zassert_ok(obs.rc_set_io, "reader refused (%d)", obs.rc_set_io);
	zassert_equal(obs.state_before, LOG_EXTDICT_UNINIT, "state %d", (int)obs.state_before);
	zassert_equal(obs.state_after_lookup, LOG_EXTDICT_UNINIT,
		      "a lookup brought the dictionary up in panic mode (state %d)",
		      (int)obs.state_after_lookup);
	zassert_equal(obs.reads_before_init, 0U, "%u storage reads before any init",
		      obs.reads_before_init);
	zassert_equal(obs.forbidden_before_init, 0U, "%u forbidden storage reads",
		      obs.forbidden_before_init);
}

ZTEST(extdict_panic_uninit, test_lookup_degrades_to_a_direct_read)
{
	/* No region table, so the address is an ordinary readable one again. */
	zassert_equal(obs.lazy_len, (int)strlen(EXTDICT_TEST_MEMORY_ALPHA),
		      "the lookup returned %d", obs.lazy_len);
	zassert_str_equal(obs.lazy, EXTDICT_TEST_MEMORY_ALPHA,
			  "a degraded lookup must read the address directly");
}

ZTEST(extdict_panic_uninit, test_explicit_init_still_works)
{
	zassert_ok(obs.rc_init, "an explicit init failed in panic mode (%d)", obs.rc_init);
	zassert_equal(obs.state_after_init, LOG_EXTDICT_READY, "state %d",
		      (int)obs.state_after_init);
	zassert_true(obs.reads_after_init > obs.reads_before_init,
		     "the explicit init did not read the storage");
	zassert_equal(reader.oob, 0U, "read outside the image");
}

ZTEST(extdict_panic_uninit, test_uncached_lookup_is_refused_after_init)
{
	zassert_equal(obs.miss_rc, -EAGAIN, "an uncached lookup returned %d, expected -EAGAIN",
		      obs.miss_rc);
	zassert_equal(obs.miss[0], '\0', "the buffer must hold a valid empty string");
	zassert_equal(obs.reads_after_miss, obs.reads_after_init,
		      "the refused lookup read the storage (%u -> %u)", obs.reads_after_init,
		      obs.reads_after_miss);
	zassert_equal(obs.forbidden_after_miss, 0U, "%u forbidden storage reads",
		      obs.forbidden_after_miss);
}
