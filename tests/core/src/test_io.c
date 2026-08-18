/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Storage-failure and reader-registration scenario.
 *
 * IO_ERROR is the one state the core does not latch: the storage may come
 * back, and with CONFIG_LOG_EXTDICT_IO_CUSTOM "coming back" means that the
 * application registers a reader, possibly after something already triggered
 * a lookup. This scenario walks the whole recovery path in the suite setup -
 * no reader, a dead reader, a reader that dies part way through the header
 * scan, a reader that dies during the CRC pass, and finally a working one -
 * recording what the core reported at each step. The tests then assert
 * against those recordings, so they do not depend on the order ztest happens
 * to run them in.
 *
 * The header read, the region-table read and the CRC pass are three separate
 * places where a read can fail; a reader that only serves the first N reads
 * reaches each of them in turn.
 */

#include <errno.h>
#include <string.h>

#include <zephyr/sys/util.h>
#include <zephyr/toolchain.h>
#include <zephyr/ztest.h>

#include <zephyr_extdict/log_extdict.h>

#include "extdict_image.h"
#include "log_extdict_internal.h"

BUILD_ASSERT(IS_ENABLED(CONFIG_LOG_EXTDICT_VERIFY_CRC),
	     "the mid-CRC failure stage needs the CRC pass to run");
BUILD_ASSERT(CONFIG_LOG_EXTDICT_CACHE_SLOTS > 0, "the cache-hit assertions need a cache");

/* A valid load reads the header, then the region table, then the payload for
 * the CRC. A reader that serves only the first read dies on the table, one
 * that serves two dies on the first CRC chunk.
 */
#define READS_HEADER      1U
#define READS_HEADER_TABLE 2U

static const char ram_str[] = "a string the firmware can read directly";

static struct extdict_test_reader dead;        /* every read fails */
static struct extdict_test_reader header_only; /* dies on the region table */
static struct extdict_test_reader table_only;  /* dies on the CRC pass */
static struct extdict_test_reader good;

static int stub_read(void *ctx, uint32_t off, void *dst, size_t len)
{
	ARG_UNUSED(ctx);
	ARG_UNUSED(off);
	ARG_UNUSED(dst);
	ARG_UNUSED(len);

	return -EIO;
}

/* Readers log_extdict_set_io() has to refuse whatever the state is. */
static const struct log_extdict_io io_without_read = {
	.read = NULL,
	.size = EXTDICT_TEST_IMG_SIZE,
};
static const struct log_extdict_io io_without_size = {
	.read = stub_read,
	.size = 0U,
};

static struct {
	enum log_extdict_state state_initial;
	int rc_set_null;
	int rc_set_without_read;
	int rc_set_without_size;
	enum log_extdict_state state_after_bad_set;

	int rc_init_no_reader;
	enum log_extdict_state state_no_reader;
	uint32_t io_errors_no_reader;

	int passthrough_len;
	uint32_t denied_after_lookup;

	int rc_set_dead;
	int rc_init_dead;
	enum log_extdict_state state_dead;
	uint32_t io_errors_dead;
	uint32_t denied_dead;

	int rc_set_header_only;
	int rc_init_header_only;
	enum log_extdict_state state_header_only;
	uint32_t io_errors_header_only;
	uint32_t reads_header_only;

	int rc_set_table_only;
	int rc_init_table_only;
	enum log_extdict_state state_table_only;
	uint32_t io_errors_table_only;
	uint32_t reads_table_only;

	int rc_set_good;
	int rc_init_good;
	enum log_extdict_state state_good;
	uint32_t io_errors_good;

	int rc_set_when_settled;
} obs;

static void *io_setup(void)
{
	char buf[64];

	extdict_test_image_build();

	extdict_test_reader_init(&dead, extdict_test_image, EXTDICT_TEST_IMG_SIZE);
	dead.fail = true;

	extdict_test_reader_init(&header_only, extdict_test_image, EXTDICT_TEST_IMG_SIZE);
	header_only.fail_after = READS_HEADER;

	extdict_test_reader_init(&table_only, extdict_test_image, EXTDICT_TEST_IMG_SIZE);
	table_only.fail_after = READS_HEADER_TABLE;

	extdict_test_reader_init(&good, extdict_test_image, EXTDICT_TEST_IMG_SIZE);

	/* 1. Nothing registered yet. */
	obs.state_initial = log_extdict_get_state();
	obs.rc_set_null = log_extdict_set_io(NULL);
	obs.rc_set_without_read = log_extdict_set_io(&io_without_read);
	obs.rc_set_without_size = log_extdict_set_io(&io_without_size);
	obs.state_after_bad_set = log_extdict_get_state();

	/* 2. Init without a reader: no storage at all. */
	obs.rc_init_no_reader = log_extdict_init();
	obs.state_no_reader = log_extdict_get_state();
	obs.io_errors_no_reader = log_extdict_get_stats()->io_errors;

	/* 3. Lookups still have to work for addresses the firmware can read. */
	obs.passthrough_len = log_extdict_get_str((uintptr_t)ram_str, buf, sizeof(buf));

	/* 4. A reader whose device is dead. Accepted although the core already
	 *    ran - IO_ERROR is not a settled dictionary.
	 */
	obs.rc_set_dead = log_extdict_set_io(&dead.io);
	obs.rc_init_dead = log_extdict_init();
	obs.state_dead = log_extdict_get_state();
	obs.io_errors_dead = log_extdict_get_stats()->io_errors;
	obs.denied_dead = dead.denied;

	/* 5. A lookup must not retry the storage once per message. */
	(void)log_extdict_get_str((uintptr_t)ram_str, buf, sizeof(buf));
	obs.denied_after_lookup = dead.denied;

	/* 6. The region-table read fails. */
	obs.rc_set_header_only = log_extdict_set_io(&header_only.io);
	obs.rc_init_header_only = log_extdict_init();
	obs.state_header_only = log_extdict_get_state();
	obs.io_errors_header_only = log_extdict_get_stats()->io_errors;
	obs.reads_header_only = header_only.reads;

	/* 7. The CRC pass fails. */
	obs.rc_set_table_only = log_extdict_set_io(&table_only.io);
	obs.rc_init_table_only = log_extdict_init();
	obs.state_table_only = log_extdict_get_state();
	obs.io_errors_table_only = log_extdict_get_stats()->io_errors;
	obs.reads_table_only = table_only.reads;

	/* 8. The storage comes back. */
	obs.rc_set_good = log_extdict_set_io(&good.io);
	obs.rc_init_good = log_extdict_init();
	obs.state_good = log_extdict_get_state();
	obs.io_errors_good = log_extdict_get_stats()->io_errors;

	/* 9. And is settled from now on. */
	obs.rc_set_when_settled = log_extdict_set_io(&good.io);

	return NULL;
}

ZTEST_SUITE(extdict_io, NULL, io_setup, NULL, NULL, NULL);

ZTEST(extdict_io, test_set_io_rejects_unusable_readers)
{
	zassert_equal(obs.state_initial, LOG_EXTDICT_UNINIT, "the core initialized itself");
	zassert_equal(obs.rc_set_null, -EINVAL, "a NULL reader was accepted (%d)",
		      obs.rc_set_null);
	zassert_equal(obs.rc_set_without_read, -EINVAL, "a reader without read() was accepted (%d)",
		      obs.rc_set_without_read);
	zassert_equal(obs.rc_set_without_size, -EINVAL, "a zero-sized image was accepted (%d)",
		      obs.rc_set_without_size);
	zassert_equal(obs.state_after_bad_set, LOG_EXTDICT_UNINIT,
		      "a refused reader must not settle the core");
}

ZTEST(extdict_io, test_missing_reader_is_an_io_error)
{
	zassert_equal(obs.rc_init_no_reader, -EIO, "init without a reader returned %d",
		      obs.rc_init_no_reader);
	zassert_equal(obs.state_no_reader, LOG_EXTDICT_IO_ERROR, "state %d",
		      (int)obs.state_no_reader);
	zassert_equal(obs.io_errors_no_reader, 1U, "%u io errors counted, expected 1",
		      obs.io_errors_no_reader);
}

ZTEST(extdict_io, test_lookups_degrade_while_storage_is_down)
{
	zassert_equal(obs.passthrough_len, (int)strlen(ram_str),
		      "a readable address stopped resolving without storage (%d)",
		      obs.passthrough_len);
	zassert_equal(obs.denied_after_lookup, obs.denied_dead,
		      "a lookup retried the dead storage (%u -> %u reads refused)", obs.denied_dead,
		      obs.denied_after_lookup);
}

ZTEST(extdict_io, test_failing_reader_is_accepted_after_io_error)
{
	zassert_ok(obs.rc_set_dead, "a reader was refused while the core was in IO_ERROR (%d)",
		   obs.rc_set_dead);
	zassert_equal(obs.rc_init_dead, -EIO, "init with a dead reader returned %d",
		      obs.rc_init_dead);
	zassert_equal(obs.state_dead, LOG_EXTDICT_IO_ERROR, "state %d", (int)obs.state_dead);
	zassert_equal(obs.io_errors_dead, 2U, "%u io errors counted, expected 2",
		      obs.io_errors_dead);
	zassert_equal(obs.denied_dead, 1U, "the header read was attempted %u times",
		      obs.denied_dead);
}

ZTEST(extdict_io, test_read_failure_during_region_table)
{
	zassert_ok(obs.rc_set_header_only, "rc %d", obs.rc_set_header_only);
	zassert_equal(obs.rc_init_header_only, -EIO, "init returned %d", obs.rc_init_header_only);
	zassert_equal(obs.state_header_only, LOG_EXTDICT_IO_ERROR, "state %d",
		      (int)obs.state_header_only);
	zassert_equal(obs.io_errors_header_only, 3U, "%u io errors counted, expected 3",
		      obs.io_errors_header_only);
	zassert_equal(obs.reads_header_only, READS_HEADER,
		      "%u reads were served before the failure, expected %u",
		      obs.reads_header_only, READS_HEADER);
	zassert_equal(header_only.oob, 0U, "read outside the image");
}

ZTEST(extdict_io, test_read_failure_during_crc_pass)
{
	zassert_ok(obs.rc_set_table_only, "rc %d", obs.rc_set_table_only);
	zassert_equal(obs.rc_init_table_only, -EIO, "init returned %d", obs.rc_init_table_only);
	zassert_equal(obs.state_table_only, LOG_EXTDICT_IO_ERROR, "state %d",
		      (int)obs.state_table_only);
	zassert_equal(obs.io_errors_table_only, 4U, "%u io errors counted, expected 4",
		      obs.io_errors_table_only);
	zassert_equal(obs.reads_table_only, READS_HEADER_TABLE,
		      "%u reads were served before the failure, expected %u", obs.reads_table_only,
		      READS_HEADER_TABLE);
	zassert_equal(table_only.oob, 0U, "read outside the image");
}

ZTEST(extdict_io, test_recovery_on_a_later_init)
{
	zassert_ok(obs.rc_set_good, "the working reader was refused (%d)", obs.rc_set_good);
	zassert_ok(obs.rc_init_good, "init did not recover (%d)", obs.rc_init_good);
	zassert_equal(obs.state_good, LOG_EXTDICT_READY, "state %d", (int)obs.state_good);
	zassert_equal(obs.io_errors_good, obs.io_errors_table_only,
		      "a successful init counted another io error");
	zassert_equal(obs.rc_set_when_settled, -EALREADY,
		      "a settled core accepted another reader (%d)", obs.rc_set_when_settled);
	zassert_equal(good.oob, 0U, "read outside the image");
}

ZTEST(extdict_io, test_lookup_after_recovery)
{
	uintptr_t base = (uintptr_t)extdict_test_mirror;
	char buf[64];
	int len;

	zassert_true(log_extdict_addr_in_dict(base + EXTDICT_TEST_OFF_ALPHA),
		     "the recovered region table does not cover the image's own region");

	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(base + EXTDICT_TEST_OFF_ALPHA, buf, sizeof(buf) - 1U);
	zassert_equal(len, (int)strlen(EXTDICT_TEST_STORAGE_ALPHA), "len %d", len);
	zassert_str_equal(buf, EXTDICT_TEST_STORAGE_ALPHA,
			  "the string must come from storage, not from the address");
	zassert_equal(buf[sizeof(buf) - 1U], 'X', "wrote past buflen");

	/* Truncation still holds after a recovery. */
	memset(buf, 'X', sizeof(buf));
	len = log_extdict_get_str(base + EXTDICT_TEST_OFF_BRAVO, buf, 6U);
	zassert_equal(len, 5, "len %d", len);
	zassert_equal(buf[5], '\0', "result not terminated");
	zassert_mem_equal(buf, EXTDICT_TEST_STORAGE_BRAVO, 5U);
	zassert_equal(buf[6], 'X', "wrote past buflen");
}

ZTEST(extdict_io, test_stats_move_in_the_right_direction)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	uintptr_t addr = (uintptr_t)extdict_test_mirror + EXTDICT_TEST_OFF_CHARLIE;
	struct log_extdict_stats before;
	char buf[64];

	/* A string nothing has asked for yet: one storage fetch. */
	before = *stats;
	zassert_equal(log_extdict_get_str(addr, buf, sizeof(buf)),
		      (int)strlen(EXTDICT_TEST_STORAGE_CHARLIE));
	zassert_equal(stats->fetches, before.fetches + 1U, "a storage fetch was not counted");
	zassert_equal(stats->cache_hits, before.cache_hits, "a storage fetch counted as a hit");

	/* The same string again: the cache answers. */
	before = *stats;
	zassert_equal(log_extdict_get_str(addr, buf, sizeof(buf)),
		      (int)strlen(EXTDICT_TEST_STORAGE_CHARLIE));
	zassert_equal(stats->cache_hits, before.cache_hits + 1U, "a cache hit was not counted");
	zassert_equal(stats->fetches, before.fetches, "a cached string went to storage");

	/* A lookup the core cannot answer: a placeholder, and no io error. */
	before = *stats;
	zassert_equal(log_extdict_get_str(0U, buf, sizeof(buf)), -EAGAIN);
	zassert_equal(stats->placeholders, before.placeholders + 1U,
		      "a refused lookup was not counted");
	zassert_equal(stats->io_errors, before.io_errors, "a refused lookup counted an io error");

	/* Reading a firmware address is neither a fetch nor a hit. */
	before = *stats;
	zassert_equal(log_extdict_get_str((uintptr_t)ram_str, buf, sizeof(buf)),
		      (int)strlen(ram_str));
	zassert_equal(stats->fetches, before.fetches, "a direct read counted as a fetch");
	zassert_equal(stats->cache_hits, before.cache_hits, "a direct read counted as a hit");
	zassert_equal(stats->placeholders, before.placeholders,
		      "a direct read counted as a placeholder");
}

ZTEST(extdict_io, test_argument_guards)
{
	char buf[16];

	zassert_equal(log_extdict_get_str((uintptr_t)ram_str, NULL, sizeof(buf)), -EINVAL,
		      "a NULL buffer was accepted");
	zassert_equal(log_extdict_get_str((uintptr_t)ram_str, buf, 0U), -EINVAL,
		      "a zero-length buffer was accepted");

	memset(buf, 'X', sizeof(buf));
	zassert_equal(log_extdict_get_str(0U, buf, sizeof(buf)), -EAGAIN,
		      "the null address was accepted");
	zassert_equal(buf[0], '\0', "the buffer must hold a valid empty string");
}
