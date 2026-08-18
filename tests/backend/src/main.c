/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/**
 * @file
 * @brief Output tests for the extdict text log backend.
 *
 * src/log_backend_extdict.c is a hand port of Zephyr's
 * subsys/logging/log_output.c: it had to be duplicated because
 * CONFIG_LOG_FMT_SECTION_STRIP depends on !LOG_OUTPUT. A duplicate drifts, so
 * the bulk of this suite is a byte-for-byte comparison of the two formatters
 * against the *same* log message:
 *
 *   - the backend under test renders into an emulated UART (see
 *     boards/native_sim.overlay) and the bytes are read back with
 *     uart_emul_get_tx_data();
 *   - a reference backend defined below hands the identical struct log_msg to
 *     log_output_msg_process() and collects the bytes in RAM.
 *
 * Both run in the same binary, on the same message, so the timestamp, the
 * source id and the package are identical by construction and every remaining
 * difference is a formatting difference. That comparison is only possible on a
 * platform that can build LOG_OUTPUT alongside the module, i.e. one where
 * LOG_FMT_SECTION_STRIP is unavailable - native_sim (Zephyr offers
 * LINKER_DEVNULL_SUPPORT on Cortex-M and 32-bit RISC-V only).
 *
 * Exercising the dictionary on such a platform needs a trick. Without the
 * strip, a format-string pointer is an ordinary readable address and the
 * backend passes the package through untouched. The core, however, resolves an
 * address through a region whenever base <= addr < base + len - it does not
 * care what the address means. So the test registers a
 * CONFIG_LOG_EXTDICT_IO_CUSTOM reader over an image whose single region covers
 * the whole log_strings section, with a payload that is a *copy* of that
 * section. Every format string and every module name of every rendered line is
 * then fetched through the dictionary, exactly as on a stripped target. One
 * string in the copy is edited (PROBE_FMT_LINKED -> PROBE_FMT_DICT) so that a
 * dictionary-served render is distinguishable from a rodata-served one:
 * test_dictionary_text_beats_rodata is the end-to-end proof of the fetch path.
 *
 * The remaining tests cover the paths that only the dictionary backend has:
 * the bring-up banner, the safe truncation of an oversized format string, the
 * oversized-package and unresolvable-address placeholders, and dropped-message
 * reporting.
 *
 * Building with -DEXTDICT_BACKEND_PANIC=ON replaces the whole set with the
 * panic-mode tests: log_panic() is a one-way switch that would leak into every
 * test running after it, so it gets its own binary (../core does the same with
 * the core's latched states). testcase.yaml has the scenarios.
 */

#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#include <zephyr/device.h>
#include <zephyr/drivers/serial/uart_emul.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/logging/log_backend.h>
#include <zephyr/logging/log_backend_std.h>
#include <zephyr/logging/log_core.h>
#include <zephyr/logging/log_ctrl.h>
#include <zephyr/logging/log_internal.h>
#include <zephyr/logging/log_output.h>
#include <zephyr/sys/crc.h>
#include <zephyr/sys/printk.h>
#include <zephyr/sys/util.h>
#include <zephyr/version.h>
#include <zephyr/ztest.h>

#include <zephyr_extdict/log_extdict.h>

#include "log_extdict_internal.h"

LOG_MODULE_REGISTER(extdict_test, LOG_LEVEL_DBG);

BUILD_ASSERT(IS_ENABLED(CONFIG_LOG_MODE_DEFERRED), "the backend is deferred-mode only");
BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_PROCESS_THREAD),
	     "the tests must be the only caller of log_process()");
BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_PRINTK),
	     "ztest's printk() output would be rendered by the backend under test");
BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_FMT_SECTION_STRIP),
	     "no LINKER_DEVNULL_SUPPORT here; the suite relies on log_strings being readable");
BUILD_ASSERT(IS_ENABLED(CONFIG_LOG_BACKEND_SHOW_COLOR) ==
		     IS_ENABLED(CONFIG_LOG_EXTDICT_BACKEND_SHOW_COLOR),
	     "the two color switches must agree or the parity comparison is meaningless");
BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_BACKEND_FORMAT_TIMESTAMP),
	     "LOG_OUTPUT_FLAG_FORMAT_TIMESTAMP is added by hand below; do not add it twice");
BUILD_ASSERT(IS_ENABLED(CONFIG_LOG_EXTDICT_IO_CUSTOM), "the suite registers its own reader");
BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH),
	     "the image is built with this firmware's build id; it must report READY");
BUILD_ASSERT(!IS_ENABLED(CONFIG_LOG_BACKEND_CRLF_NONE),
	     "the suite locates line ends; a build without them needs different assertions");

#define COLOR_ON IS_ENABLED(CONFIG_LOG_EXTDICT_BACKEND_SHOW_COLOR)

#define COLOR_DEFAULT "\x1B[0m"
#define COLOR_RED     "\x1B[1;31m"
#define COLOR_YELLOW  "\x1B[1;33m"

#ifdef CONFIG_LOG_EXTDICT_BACKEND_SHOW_COLOR
#define COLOR_RESET COLOR_DEFAULT
#else
#define COLOR_RESET ""
#endif

#ifdef CONFIG_LOG_BACKEND_CRLF_LFONLY
#define EOL "\n"
#else
#define EOL "\r\n"
#endif

/* What every non-raw message ends with: the color is reset unconditionally
 * (color_print(false, ...) of log_output.c), then the line ends.
 */
#define MSG_END COLOR_RESET EOL

/* The source field, as it appears in front of the message text. */
#ifdef CONFIG_LOG_BACKEND_SKIP_SOURCE
#define SRC_FIELD ""
#else
#define SRC_FIELD "extdict_test: "
#endif

/* -------------------------------------------------------------- capture ---- */

#define LOG_UART_NODE DT_PHANDLE_BY_IDX(DT_CHOSEN(zephyr_log_uart), uarts, 0)

static const struct device *const cap_uart = DEVICE_DT_GET(LOG_UART_NODE);

/* Room for the overflow test, which renders a whole log buffer in one go. */
#define CAP_SIZE 16384

static char ext_cap[CAP_SIZE];
static size_t ext_len;
static char ref_cap[CAP_SIZE];
static size_t ref_len;

/* Everything the backend emitted before the first test ran: the banner. */
static char boot_cap[512];
static size_t boot_len;

/* ---------------------------------------------------- reference backend ---- */

/* A second backend fed the same messages, formatting them with the stock
 * log_output.c. Its flags are log_backend_std_get_flags() - what every in-tree
 * text backend passes - plus LOG_OUTPUT_FLAG_FORMAT_TIMESTAMP, which
 * log_backend_extdict.c hardcodes (EXTDICT_FORMAT_TIMESTAMP) because the stock
 * CONFIG_LOG_BACKEND_FORMAT_TIMESTAMP depends on a symbol only in-tree
 * backends can select.
 */
static uint8_t ref_line_buf[128];

static int ref_char_out(uint8_t *data, size_t length, void *ctx)
{
	ARG_UNUSED(ctx);

	for (size_t i = 0; i < length; i++) {
		if (ref_len < (sizeof(ref_cap) - 1U)) {
			ref_cap[ref_len++] = (char)data[i];
		}
	}

	return (int)length;
}

LOG_OUTPUT_DEFINE(ref_output, ref_char_out, ref_line_buf, sizeof(ref_line_buf));

static uint32_t ref_flags(void)
{
	return log_backend_std_get_flags() | LOG_OUTPUT_FLAG_FORMAT_TIMESTAMP;
}

static void ref_process(const struct log_backend *const backend, union log_msg_generic *msg)
{
	ARG_UNUSED(backend);

	log_output_msg_process(&ref_output, &msg->log, ref_flags());
}

static void ref_dropped(const struct log_backend *const backend, uint32_t cnt)
{
	ARG_UNUSED(backend);

	log_output_dropped_process(&ref_output, cnt);
}

static void ref_panic(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);

	log_output_flush(&ref_output);
}

static void ref_init(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);
}

static const struct log_backend_api ref_api = {
	.process = ref_process,
	.dropped = ref_dropped,
	.panic = ref_panic,
	.init = ref_init,
};

LOG_BACKEND_DEFINE(log_backend_extdict_ref, ref_api, true);

/* --------------------------------------------------- dictionary image ------ */

/* Present whenever CONFIG_LOG_FMT_SECTION is set (which CONFIG_LOG_EXTDICT
 * selects). Without the strip the section is ordinary rodata and may be read.
 */
extern char _log_strings_list_start[];
extern char _log_strings_list_end[];

/* The one string whose dictionary copy is edited. Both spellings must be the
 * same length so that the edit cannot move any neighbouring string.
 */
#define PROBE_FMT_LINKED "extdict-probe: RODATA! text n=%d"
#define PROBE_FMT_DICT   "extdict-probe: DICTNRY text n=%d"
BUILD_ASSERT(sizeof(PROBE_FMT_LINKED) == sizeof(PROBE_FMT_DICT));

/* The generator aligns the first region's file_off to 256 (doc/format.md). */
#define IMAGE_PAYLOAD_OFF 256U
#define IMAGE_MAX         32768U

static uint8_t image[IMAGE_MAX] __aligned(8);
static uint32_t image_len;
static uint32_t payload_len;
static uint32_t region_base;
static char image_build_str[EXTDICT_BUILD_STR_SZ];

/* Set by the unresolvable-address test to make every storage read fail. */
static bool io_poison;

static int image_read(void *ctx, uint32_t off, void *dst, size_t len)
{
	ARG_UNUSED(ctx);

	if (io_poison) {
		return -EIO;
	}

	if (((uint64_t)off + (uint64_t)len) > (uint64_t)image_len) {
		return -EIO;
	}

	memcpy(dst, &image[off], len);

	return 0;
}

static struct log_extdict_io test_io = {
	.read = image_read,
	.ctx = NULL,
};

static uint8_t *find_bytes(uint8_t *hay, size_t haylen, const void *needle, size_t nlen)
{
	if ((nlen == 0U) || (haylen < nlen)) {
		return NULL;
	}

	for (size_t i = 0U; (i + nlen) <= haylen; i++) {
		if (memcmp(&hay[i], needle, nlen) == 0) {
			return &hay[i];
		}
	}

	return NULL;
}

/* Link-time address of a string that lives in the log_strings section, found
 * through the (byte-identical) payload copy. 0 when it is not there.
 */
static __maybe_unused uint32_t dict_addr_of(const char *str)
{
	uint8_t *p = find_bytes(&image[IMAGE_PAYLOAD_OFF], payload_len, str, strlen(str) + 1U);

	return (p == NULL) ? 0U : (region_base + (uint32_t)(p - &image[IMAGE_PAYLOAD_OFF]));
}

static int build_image(void)
{
	struct extdict_hdr *hdr = (struct extdict_hdr *)image;
	struct extdict_region *reg = (struct extdict_region *)&image[EXTDICT_HEADER_LEN];
	uint8_t *payload = &image[IMAGE_PAYLOAD_OFF];
	const char *version = STRINGIFY(BUILD_VERSION);
	size_t sec_len = (size_t)(_log_strings_list_end - _log_strings_list_start);

	if (sec_len == 0U) {
		return -ENOENT;
	}

	if ((IMAGE_PAYLOAD_OFF + sec_len) > sizeof(image)) {
		return -ENOMEM;
	}

	memset(image, 0, sizeof(image));
	memcpy(payload, _log_strings_list_start, sec_len);

	payload_len = (uint32_t)sec_len;
	image_len = IMAGE_PAYLOAD_OFF + payload_len;
	region_base = (uint32_t)(uintptr_t)_log_strings_list_start;

#ifndef EXTDICT_BACKEND_PANIC
	{
		/* One occurrence only, otherwise the probe proves nothing. The
		 * string is in the section because a test logs it, so the edit
		 * only applies to the build that has that test.
		 */
		uint8_t *probe =
			find_bytes(payload, sec_len, PROBE_FMT_LINKED, sizeof(PROBE_FMT_LINKED));

		if (probe == NULL) {
			return -ENOENT;
		}

		if (find_bytes(probe + 1, sec_len - (size_t)((probe + 1) - payload),
			       PROBE_FMT_LINKED, sizeof(PROBE_FMT_LINKED)) != NULL) {
			return -EEXIST;
		}

		memcpy(probe, PROBE_FMT_DICT, sizeof(PROBE_FMT_DICT));
	}
#endif

	memcpy(image_build_str, version, MIN(strlen(version), sizeof(image_build_str) - 1U));

	hdr->magic[0] = EXTDICT_MAGIC0;
	hdr->magic[1] = EXTDICT_MAGIC1;
	hdr->magic[2] = EXTDICT_MAGIC2;
	hdr->magic[3] = EXTDICT_MAGIC3;
	hdr->version = EXTDICT_VERSION;
	hdr->header_len = EXTDICT_HEADER_LEN;
	hdr->flags = EXTDICT_FLAG_HAS_CRC;
	hdr->build_id = log_extdict_expected_build_id();
	hdr->payload_len = payload_len;
	hdr->payload_crc32 = crc32_ieee_update(0U, payload, payload_len);
	hdr->region_count = 1;
	memcpy(hdr->build_str, image_build_str, sizeof(hdr->build_str));

	reg[0].base = region_base;
	reg[0].len = payload_len;
	reg[0].file_off = IMAGE_PAYLOAD_OFF;

	test_io.size = image_len;

	return 0;
}

/* ---------------------------------------------------------- test plumbing -- */

static int setup_rc;

static const char hexdig[] = "0123456789abcdef";

static __maybe_unused bool is_hex(char c)
{
	return (c != '\0') && (strchr(hexdig, c) != NULL);
}

/* Renders control characters so that a failed comparison is readable. */
static const char *escape(const char *in, size_t len, char *out, size_t outsz)
{
	size_t o = 0U;

	for (size_t i = 0U; i < len; i++) {
		unsigned char c = (unsigned char)in[i];

		if ((o + 6U) >= outsz) {
			out[o++] = '~';
			break;
		}

		if (c == '\r') {
			out[o++] = '\\';
			out[o++] = 'r';
		} else if (c == '\n') {
			out[o++] = '\\';
			out[o++] = 'n';
		} else if (c == 0x1BU) {
			out[o++] = '\\';
			out[o++] = 'e';
		} else if ((c >= 0x20U) && (c < 0x7FU)) {
			out[o++] = (char)c;
		} else {
			out[o++] = '\\';
			out[o++] = 'x';
			out[o++] = hexdig[c >> 4];
			out[o++] = hexdig[c & 0x0FU];
		}
	}

	out[o] = '\0';

	return out;
}

static char esc_a[2048];
static char esc_b[2048];

/* Width of @p len bytes as a terminal shows them: color escape sequences take
 * no columns. log_output.c leaves them out of the prefix length it hands to the
 * hexdump indentation for exactly that reason.
 */
static __maybe_unused size_t printable_width(const char *s, size_t len)
{
	size_t w = 0U;

	for (size_t i = 0U; i < len; i++) {
		if (s[i] != 0x1B) {
			w++;
			continue;
		}

		while ((i < len) && (s[i] != 'm')) {
			i++;
		}
	}

	return w;
}

/* Where the timestamp starts: the tag, when the build has one, goes in front
 * of it (and CONFIG_LOG_TAG_MAX_LEN > 0 means there is always a tag, empty or
 * not).
 */
static __maybe_unused size_t ts_off(void)
{
	const char *tag = z_log_get_tag();

	return (tag != NULL) ? (strlen(tag) + 1U) : 0U;
}

static void capture_take(void)
{
	uint32_t n;

	do {
		n = uart_emul_get_tx_data(cap_uart, (uint8_t *)&ext_cap[ext_len],
					  sizeof(ext_cap) - ext_len - 1U);
		ext_len += n;
	} while ((n > 0U) && (ext_len < (sizeof(ext_cap) - 1U)));

	ext_cap[ext_len] = '\0';
	ref_cap[ref_len] = '\0';
}

static void capture_reset(void)
{
	ext_len = 0U;
	ref_len = 0U;
	capture_take();
	ext_len = 0U;
	ref_len = 0U;
	ext_cap[0] = '\0';
	ref_cap[0] = '\0';
}

/* Renders every queued message through both backends and refreshes both
 * captures. Bounded so that a misbehaving log core cannot hang the suite.
 */
static void drain_logs(void)
{
	/* Captured after every message rather than at the end: the emulated
	 * UART's TX FIFO only has to hold one line at a time.
	 */
	for (int i = 0; i < 4096; i++) {
		bool more = log_process();

		capture_take();

		if (!more) {
			break;
		}
	}

	/* log_process() reports dropped messages even when it found nothing to
	 * render, so one more call is needed after the queue ran dry.
	 */
	(void)log_process();

	capture_take();
}

static __maybe_unused void assert_parity(const char *what)
{
	zassert_true(ext_len < (sizeof(ext_cap) - 1U), "%s: extdict capture overflowed", what);
	zassert_true(ref_len < (sizeof(ref_cap) - 1U), "%s: reference capture overflowed", what);

	zassert_equal(ext_len, ref_len,
		      "%s: %zu bytes from log_backend_extdict, %zu from log_output.c\n"
		      "  extdict: \"%s\"\n"
		      "  output : \"%s\"",
		      what, ext_len, ref_len, escape(ext_cap, ext_len, esc_a, sizeof(esc_a)),
		      escape(ref_cap, ref_len, esc_b, sizeof(esc_b)));

	zassert_mem_equal(ext_cap, ref_cap, ext_len,
			  "%s: log_backend_extdict and log_output.c disagree\n"
			  "  extdict: \"%s\"\n"
			  "  output : \"%s\"",
			  what, escape(ext_cap, ext_len, esc_a, sizeof(esc_a)),
			  escape(ref_cap, ref_len, esc_b, sizeof(esc_b)));
}

static void assert_contains(const char *hay, const char *needle, const char *what)
{
	zassert_not_null(strstr(hay, needle), "%s: \"%s\" not in \"%s\"", what,
			 escape(needle, strlen(needle), esc_b, sizeof(esc_b)),
			 escape(hay, strlen(hay), esc_a, sizeof(esc_a)));
}

static __maybe_unused void assert_absent(const char *hay, const char *needle, const char *what)
{
	zassert_is_null(strstr(hay, needle), "%s: \"%s\" unexpectedly in \"%s\"", what,
			escape(needle, strlen(needle), esc_b, sizeof(esc_b)),
			escape(hay, strlen(hay), esc_a, sizeof(esc_a)));
}

static __maybe_unused size_t count_occurrences(const char *hay, const char *needle)
{
	size_t n = 0U;
	const char *p = hay;

	while ((p = strstr(p, needle)) != NULL) {
		n++;
		p += strlen(needle);
	}

	return n;
}

static __maybe_unused const struct log_backend *extdict_backend(void)
{
	return log_backend_get_by_name("log_backend_extdict");
}

static void *backend_setup(void)
{
	setup_rc = build_image();

	if (setup_rc == 0) {
		setup_rc = log_extdict_set_io(&test_io);
	}

	if (setup_rc == 0) {
		/* The dictionary is opened by the backend on the first message
		 * it processes, and that is also when the banner is printed.
		 * Everything queued during boot is rendered here so that no
		 * test sees output it did not produce.
		 */
		capture_reset();
		LOG_INF("extdict backend suite start");
		drain_logs();

		boot_len = MIN(ext_len, sizeof(boot_cap) - 1U);
		memcpy(boot_cap, ext_cap, boot_len);
		boot_cap[boot_len] = '\0';
	}

	return NULL;
}

static void backend_before(void *fixture)
{
	ARG_UNUSED(fixture);

	zassert_ok(setup_rc, "test setup failed (%d)", setup_rc);
	zassert_equal(log_extdict_get_state(), LOG_EXTDICT_READY, "dictionary state %d",
		      (int)log_extdict_get_state());

	io_poison = false;

	/* Anything another module queued before this test started - the kernel
	 * logs a line per thread creation, and ztest creates one per test - is
	 * rendered and thrown away here, so that a capture holds only what its
	 * own test produced.
	 */
	drain_logs();
	capture_reset();
}

ZTEST_SUITE(extdict_backend, NULL, backend_setup, backend_before, NULL, NULL);

#ifndef EXTDICT_BACKEND_PANIC

/* ------------------------------------------------------------- the tests -- */

ZTEST(extdict_backend, test_banner_printed_once_with_state)
{
	char expect[192];
	uint64_t id = log_extdict_expected_build_id();

	snprintk(expect, sizeof(expect),
		 "extdict: dictionary ready, build '%s' id 0x%08x%08x, expected 0x%08x%08x" EOL,
		 log_extdict_build_str(), (uint32_t)(id >> 32), (uint32_t)id,
		 (uint32_t)(id >> 32), (uint32_t)id);

	zassert_str_equal(log_extdict_build_str(), image_build_str,
			  "the banner must report the image's build string");

	zassert_true(boot_len >= strlen(expect), "only %zu bytes of boot output: \"%s\"", boot_len,
		     escape(boot_cap, boot_len, esc_a, sizeof(esc_a)));

	zassert_mem_equal(boot_cap, expect, strlen(expect),
			  "banner mismatch\n  got     : \"%s\"\n  expected: \"%s\"",
			  escape(boot_cap, MIN(boot_len, strlen(expect) + 8U), esc_a, sizeof(esc_a)),
			  escape(expect, strlen(expect), esc_b, sizeof(esc_b)));

	zassert_equal(count_occurrences(boot_cap, "extdict: dictionary"), 1U,
		      "the banner is not emitted exactly once: \"%s\"",
		      escape(boot_cap, boot_len, esc_a, sizeof(esc_a)));

	/* And never again once the dictionary has settled. */
	LOG_INF("after the banner");
	drain_logs();
	assert_absent(ext_cap, "extdict: dictionary", "banner repeated");
}

ZTEST(extdict_backend, test_parity_info)
{
	size_t ts = ts_off();

	LOG_INF("plain info line");
	drain_logs();

	assert_parity("info line");
	assert_contains(ext_cap, SRC_FIELD "plain info line" MSG_END, "info line");
	assert_contains(ext_cap, "<inf> ", "info line");

	/* "[hh:mm:ss.mmm,uuu] " - the formatted stamp of log_output.c, which
	 * this backend hardcodes.
	 */
	zassert_true(ext_len > (ts + 19U), "line too short");
	zassert_equal(ext_cap[ts + 0U], '[', "no timestamp");
	zassert_equal(ext_cap[ts + 3U], ':', "timestamp field 1");
	zassert_equal(ext_cap[ts + 6U], ':', "timestamp field 2");
	zassert_equal(ext_cap[ts + 9U], '.', "timestamp field 3");
	zassert_equal(ext_cap[ts + 13U], ',', "timestamp field 4");
	zassert_equal(ext_cap[ts + 17U], ']', "timestamp end");
	zassert_equal(ext_cap[ts + 18U], ' ', "timestamp separator");
}

ZTEST(extdict_backend, test_parity_debug_uses_function_prefix)
{
	LOG_DBG("debug line %d", 42);
	drain_logs();

	assert_parity("debug line");
	assert_contains(ext_cap, "<dbg> ", "debug line");
	assert_contains(ext_cap, ": debug line 42" MSG_END, "debug line");

	if (!IS_ENABLED(CONFIG_LOG_BACKEND_SKIP_SOURCE)) {
		/* log_output.c joins module and function with a dot for the
		 * levels in LOG_FUNCTION_PREFIX_MASK; the function name itself
		 * is the first argument the LOG_DBG macro prepends.
		 */
		assert_contains(ext_cap, "extdict_test.", "debug line");
		assert_absent(ext_cap, "extdict_test: ", "debug line");
	}
}

ZTEST(extdict_backend, test_parity_warning_colors)
{
	LOG_WRN("careful %s", "now");
	drain_logs();

	assert_parity("warning line");
	assert_contains(ext_cap, "<wrn> ", "warning line");
	assert_contains(ext_cap, "careful now" MSG_END, "warning line");

	if (COLOR_ON) {
		assert_contains(ext_cap, COLOR_YELLOW "<wrn> ", "warning line");
		/* The escape sequence starts right after the timestamp. */
		zassert_equal(ext_cap[ts_off() + 19U], 0x1B,
			      "color does not start after the timestamp");
	} else {
		assert_absent(ext_cap, "\x1B[", "warning line");
	}
}

ZTEST(extdict_backend, test_parity_error_colors)
{
	LOG_ERR("failed with %d", -5);
	drain_logs();

	assert_parity("error line");
	assert_contains(ext_cap, "<err> ", "error line");
	assert_contains(ext_cap, "failed with -5" MSG_END, "error line");

	if (COLOR_ON) {
		assert_contains(ext_cap, COLOR_RED "<err> ", "error line");
	} else {
		assert_absent(ext_cap, "\x1B[", "error line");
	}
}

ZTEST(extdict_backend, test_parity_argument_types)
{
	/* A non-const array is an RW string: the log core appends its bytes to
	 * the package and cbpprintf() patches the pointer at render time - in
	 * the backend's *copy* of the package, which is the interesting part.
	 * The long long and the double force 8 byte alignment inside it.
	 */
	char rw[] = "rw-string";

	LOG_INF("d=%d u=%u x=%08x c=%c s=%s r=%s p=%p lld=%lld f=%.3f", -7, 4000000000U,
		0xdeadbeefU, 'Z', "ro-string", rw, (void *)0x1234, -1234567890123LL, 1.5);
	drain_logs();

	assert_parity("argument types");
	assert_contains(ext_cap,
			"d=-7 u=4000000000 x=deadbeef c=Z s=ro-string r=rw-string p=0x1234 "
			"lld=-1234567890123 f=1.500" MSG_END,
			"argument types");
}

ZTEST(extdict_backend, test_parity_raw_strings)
{
	/* Raw messages get no prefix, no color and no trailing newline of their
	 * own; what they do get is a <CR> in front of every <LF>, from the
	 * cr_out_func() path. LOG_RAW and LOG_PRINTK differ only in the source
	 * pointer they carry (1 and NULL), which log_output.c inspects.
	 */
	LOG_RAW("raw %d\nsecond\n", 1);
	drain_logs();

	assert_parity("LOG_RAW");
	zassert_equal(ext_len, strlen("raw 1\r\nsecond\r\n"), "got \"%s\"",
		      escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));
	zassert_mem_equal(ext_cap, "raw 1\r\nsecond\r\n", ext_len, "got \"%s\"",
			  escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));

	capture_reset();

	LOG_PRINTK("printk %d\n", 2);
	drain_logs();

	assert_parity("LOG_PRINTK");
	zassert_equal(ext_len, strlen("printk 2\r\n"), "got \"%s\"",
		      escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));
	zassert_mem_equal(ext_cap, "printk 2\r\n", ext_len, "got \"%s\"",
			  escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));
}

ZTEST(extdict_backend, test_parity_tag)
{
#if CONFIG_LOG_TAG_MAX_LEN > 0
	zassert_ok(log_set_tag("XT"), "the tag was refused");

	LOG_INF("tagged line");
	drain_logs();

	assert_parity("tagged line");
	zassert_mem_equal(ext_cap, "XT [", 4U, "the tag does not precede the timestamp: \"%s\"",
			  escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));

	/* Back to the empty default tag the rest of the suite assumes. */
	zassert_ok(log_set_tag(""), "the tag could not be cleared");
#else
	ztest_test_skip();
#endif
}

/* KNOWN DIVERGENCE - see README.md.
 *
 * A local-domain message whose source pointer is NULL has no source id.
 * log_output.c then omits the source field entirely (log_output_msg_process()
 * passes sname = NULL and ids_print() skips it), while
 * log_backend_extdict.c's source_name_get() returns the literal "?" and the
 * line carries a "?: " field the stock backend would not print.
 *
 * No in-tree call site reaches it: the only NULL-source producer is
 * z_log_vprintk(), which uses LOG_LEVEL_INTERNAL_RAW_STRING and therefore
 * prints no prefix at all. Application code calling z_log_msg_runtime_create()
 * directly with a normal level does reach it, which is what this test does.
 *
 * The test records the current behaviour rather than failing the suite. When
 * the backend is fixed, the last assertion below fails - replace the whole
 * body with assert_parity("source-less message").
 */
ZTEST(extdict_backend, test_source_less_message_diverges)
{
	if (IS_ENABLED(CONFIG_LOG_BACKEND_SKIP_SOURCE)) {
		/* Neither backend prints a source field at all. */
		ztest_test_skip();
	}

	z_log_msg_runtime_create(Z_LOG_LOCAL_DOMAIN_ID, NULL, LOG_LEVEL_INF, NULL, 0, 0,
				 "no source here %d", 5);
	drain_logs();

	assert_contains(ref_cap, "no source here 5" MSG_END, "source-less message");
	assert_absent(ref_cap, "?", "source-less message");
	assert_contains(ext_cap, "?: no source here 5" MSG_END, "source-less message");

	zassert_equal(ext_len, ref_len + strlen("?: "),
		      "the source-less divergence is gone - make this test "
		      "assert_parity() instead");
}

/* 21 bytes: two hexdump lines, the second one partial, with printable and
 * non-printable bytes on both.
 */
static const uint8_t hexdump_data[] = {
	0x48, 0x65, 0x78, 0x00, 0x64, 0x75, 0x6d, 0x70,
	0x20, 0x6c, 0x69, 0x6e, 0x65, 0x21, 0x7f, 0xff,
	0x41, 0x42, 0x43, 0x0a, 0x09,
};

/* The exact column layout of log_output.c: 8 bytes, an extra space, 8 more
 * bytes, '|', then the same split for the printable column.
 */
#define HEXDUMP_LINE0 "48 65 78 00 64 75 6d 70  20 6c 69 6e 65 21 7f ff |Hex.dump  line!.."
#define HEXDUMP_LINE1 "41 42 43 0a 09                                   |ABC..            "

BUILD_ASSERT(sizeof(HEXDUMP_LINE0) == sizeof(HEXDUMP_LINE1));

ZTEST(extdict_backend, test_parity_hexdump_layout)
{
	const char *msg;
	const char *line;
	size_t prefix_bytes;
	size_t indent;

	LOG_HEXDUMP_INF(hexdump_data, sizeof(hexdump_data), "hexdump label");
	drain_logs();

	assert_parity("hexdump");

	/* The hexdump columns line up under the message text, i.e. they are
	 * indented by the width the prefix occupies on a terminal - color
	 * escape sequences do not count.
	 */
	msg = strstr(ext_cap, "hexdump label");
	zassert_not_null(msg, "no hexdump label in \"%s\"",
			 escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));
	prefix_bytes = (size_t)(msg - ext_cap);
	indent = printable_width(ext_cap, prefix_bytes);

	line = strstr(ext_cap, HEXDUMP_LINE0);
	zassert_not_null(line, "first hexdump line missing from \"%s\"",
			 escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));
	zassert_equal((size_t)(line - ext_cap), prefix_bytes + strlen("hexdump label" EOL) + indent,
		      "first hexdump line is not indented by the %zu column prefix", indent);

	line = strstr(ext_cap, HEXDUMP_LINE1);
	zassert_not_null(line, "second hexdump line missing from \"%s\"",
			 escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));

	/* Every hexdump line is preceded by an end of line and that many
	 * spaces.
	 */
	for (size_t i = 1U; i <= indent; i++) {
		zassert_equal(*(line - i), ' ', "hexdump line indented by %zu spaces, expected %zu",
			      i - 1U, indent);
	}

	zassert_equal(*(line - indent - 1U), '\n',
		      "hexdump line not preceded by an end of line");

	/* The hexdump is the last thing on the line: the color reset and the
	 * final end of line follow it directly.
	 */
	assert_contains(ext_cap, HEXDUMP_LINE1 MSG_END, "hexdump");
}

ZTEST(extdict_backend, test_dictionary_text_beats_rodata)
{
	uint32_t addr = dict_addr_of(PROBE_FMT_DICT);

	zassert_true(addr != 0U, "the probe string is not in the dictionary payload");
	zassert_true(log_extdict_addr_in_dict(addr),
		     "the region does not cover the format string at 0x%08x", addr);

	LOG_INF(PROBE_FMT_LINKED, 7);
	drain_logs();

	/* The linked image and the dictionary hold different text for this one
	 * format string. Whatever the backend printed says which one it read.
	 */
	assert_contains(ext_cap, "extdict-probe: DICTNRY text n=7", "dictionary fetch");
	assert_absent(ext_cap, "extdict-probe: RODATA! text n=7", "dictionary fetch");

	/* And the reference backend, which dereferences the pointer, printed
	 * the linked text - so the two really are different strings.
	 */
	assert_contains(ref_cap, "extdict-probe: RODATA! text n=7", "dictionary fetch");

	zassert_true(log_extdict_get_stats()->fetches > 0U,
		     "no string was ever fetched from storage");
}

#define D10 "0123456789"

/* CONFIG_LOG_EXTDICT_FMT_BUF_SIZE - 2 characters, so that the fetch of
 * TRUNC_FMT keeps the filler and the '%' of "%d" but not the 'd'. Rendering
 * that would walk cbvprintf() past the end of the buffer; fmt_sanitize() has
 * to cut the dangling conversion off first.
 */
#define TRUNC_FILLER D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 "ABCDEF"
#define TRUNC_FMT    TRUNC_FILLER "%d"

BUILD_ASSERT((sizeof(TRUNC_FILLER) - 1U) == (CONFIG_LOG_EXTDICT_FMT_BUF_SIZE - 2U),
	     "the filler must leave the '%' of \"%d\" on the last fetched byte");

/* Comfortably longer than the fetch buffer, no conversion anywhere. */
#define LONG_FILLER D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10 D10
BUILD_ASSERT((sizeof(LONG_FILLER) - 1U) > CONFIG_LOG_EXTDICT_FMT_BUF_SIZE);

ZTEST(extdict_backend, test_long_format_string_truncates_safely)
{
	char expect[CONFIG_LOG_EXTDICT_FMT_BUF_SIZE];
	const char *p;

	LOG_INF(TRUNC_FMT, 424242);
	drain_logs();

	/* The filler survives, the argument cannot be rendered without its
	 * conversion, and nothing beyond the buffer leaked into the line.
	 */
	assert_contains(ext_cap, TRUNC_FILLER MSG_END, "truncated conversion");
	assert_absent(ext_cap, "424242", "truncated conversion");
	assert_absent(ext_cap, TRUNC_FILLER "%", "truncated conversion");

	/* The message really did carry the argument - the reference backend,
	 * which has the whole format string, printed it.
	 */
	assert_contains(ref_cap, TRUNC_FILLER "424242", "truncated conversion");

	capture_reset();

	LOG_INF(LONG_FILLER);
	drain_logs();

	/* CONFIG_LOG_EXTDICT_FMT_BUF_SIZE - 1 characters, then the line ends. */
	memcpy(expect, LONG_FILLER, sizeof(expect) - 1U);
	expect[sizeof(expect) - 1U] = '\0';

	assert_contains(ext_cap, expect, "truncated literal");
	assert_absent(ext_cap, LONG_FILLER, "truncated literal");

	p = strstr(ext_cap, expect);
	zassert_equal(p[sizeof(expect) - 1U], MSG_END[0],
		      "the truncated line does not end right after %d characters",
		      (int)sizeof(expect) - 1);
}

ZTEST(extdict_backend, test_oversized_package_renders_bounded_placeholder)
{
	static char big[600];
	char expect[64];

	memset(big, 'B', sizeof(big) - 1U);
	big[sizeof(big) - 1U] = '\0';

	LOG_INF("%s", big);
	drain_logs();

	/* The reference backend proves the package really was oversized. */
	assert_contains(ref_cap, big, "oversized package");

	snprintk(expect, sizeof(expect), " byte package exceeds %u byte buffer>",
		 (uint32_t)CONFIG_LOG_EXTDICT_PKG_BUF_SIZE);

	assert_contains(ext_cap, "<extdict: ", "oversized package");
	assert_contains(ext_cap, expect, "oversized package");
	assert_absent(ext_cap, "BBBBBBBBBB", "oversized package");

	zassert_true(ext_len < 200U, "the placeholder line is not bounded (%zu bytes)", ext_len);
}

#define POISON_FMT "extdict-poison %d %d %d"

ZTEST(extdict_backend, test_unresolvable_address_renders_placeholder)
{
	uint32_t addr = dict_addr_of(POISON_FMT);
	uint32_t io_errors;
	char expect[32];
	const char *p;

	zassert_true(addr != 0U, "the poison format string is not in the dictionary payload");

	/* Warm the module name so that only the format string is unresolvable:
	 * a cache hit needs no storage read.
	 */
	LOG_INF("warm the source name");
	drain_logs();
	capture_reset();

	io_errors = log_extdict_get_stats()->io_errors;

	io_poison = true;
	LOG_INF(POISON_FMT, 1, 2, 3);
	drain_logs();
	io_poison = false;

	snprintk(expect, sizeof(expect), "<dict!0x%08x>", addr);

	if (!IS_ENABLED(CONFIG_LOG_BACKEND_SKIP_SOURCE)) {
		/* Only the format string is unresolvable: the module name came
		 * from the cache. Without a cache there is nothing to warm and
		 * the source renders as the "?" of source_name_get().
		 */
		assert_contains(ext_cap,
				(CONFIG_LOG_EXTDICT_CACHE_SLOTS > 0) ? "extdict_test: " : "?: ",
				"unresolvable address");
	}

	assert_contains(ext_cap, expect, "unresolvable address");
	assert_absent(ext_cap, "extdict-poison", "unresolvable address");

	/* The raw package follows as hex, 16 bytes at most, then ".." because
	 * this one is longer (a header plus three ints).
	 */
	p = strstr(ext_cap, expect) + strlen(expect);
	for (int i = 0; i < 16; i++) {
		zassert_equal(p[3 * i], ' ', "byte %d of the package hex is not separated", i);
		zassert_true(is_hex(p[(3 * i) + 1]), "byte %d is not hex", i);
		zassert_true(is_hex(p[(3 * i) + 2]), "byte %d is not hex", i);
	}

	zassert_mem_equal(&p[48], "..", 2U, "the truncated package is not marked");
	assert_contains(ext_cap, MSG_END, "unresolvable address");

	zassert_true(log_extdict_get_stats()->io_errors > io_errors,
		     "the failed read was not counted");
}

#ifdef CONFIG_LOG_EXTDICT_BACKEND_SHOW_COLOR
#define DROPPED_PREFIX  COLOR_RED
#define DROPPED_POSTFIX COLOR_DEFAULT
#else
#define DROPPED_PREFIX  ""
#define DROPPED_POSTFIX ""
#endif

/* log_output_dropped_process() hardcodes CRLF, and so does the backend. */
#define DROPPED_LINE(_n) DROPPED_PREFIX "--- " _n " messages dropped ---\r\n" DROPPED_POSTFIX

ZTEST(extdict_backend, test_dropped_report)
{
	const struct log_backend *ext = extdict_backend();
	const struct log_backend *ref = log_backend_get_by_name("log_backend_extdict_ref");
	static const char expect[] = DROPPED_LINE("3");

	zassert_not_null(ext, "log_backend_extdict is not registered");
	zassert_not_null(ref, "the reference backend is not registered");

	log_backend_dropped(ext, 3U);
	log_backend_dropped(ref, 3U);
	capture_take();

	assert_parity("dropped report");

	zassert_equal(ext_len, strlen(expect), "got \"%s\"",
		      escape(ext_cap, ext_len, esc_a, sizeof(esc_a)));
	zassert_mem_equal(ext_cap, expect, strlen(expect), "got \"%s\", expected \"%s\"",
			  escape(ext_cap, ext_len, esc_a, sizeof(esc_a)),
			  escape(expect, strlen(expect), esc_b, sizeof(esc_b)));

	/* The count is clamped, exactly as log_output_dropped_process() does. */
	capture_reset();
	log_backend_dropped(ext, 123456U);
	log_backend_dropped(ref, 123456U);
	capture_take();

	assert_parity("dropped report clamp");
	assert_contains(ext_cap, DROPPED_LINE("9999"), "dropped report clamp");
}

ZTEST(extdict_backend, test_dropped_report_from_overflow)
{
	const char *start;
	const char *end;
	char line[64];
	size_t len;

	/* CONFIG_LOG_BUFFER_SIZE cannot hold this many messages and
	 * CONFIG_LOG_MODE_OVERFLOW drops the oldest ones, so the report comes
	 * from the log core through the backend's dropped() handler rather than
	 * from a direct call.
	 */
	for (int i = 0; i < 150; i++) {
		LOG_INF("overflow filler %d", i);
	}

	/* log_core.c gates the report on uptime > CONFIG_LOG_FAILURE_REPORT_PERIOD. */
	k_sleep(K_MSEC(2));
	drain_logs();

	start = strstr(ext_cap, "--- ");
	zassert_not_null(start, "no dropped report in %zu bytes of output", ext_len);

	end = strstr(start, " messages dropped ---");
	zassert_not_null(end, "malformed dropped report");
	len = (size_t)(end - start) + strlen(" messages dropped ---");
	zassert_true(len < sizeof(line), "malformed dropped report");
	memcpy(line, start, len);
	line[len] = '\0';

	assert_contains(ref_cap, line, "dropped report from overflow");
	zassert_equal(count_occurrences(ext_cap, " messages dropped ---"),
		      count_occurrences(ref_cap, " messages dropped ---"),
		      "the two backends reported a different number of times");
}

ZTEST(extdict_backend, test_backend_api_contract)
{
	const struct log_backend *ext = extdict_backend();

	zassert_not_null(ext);
	zassert_true(log_backend_is_active(ext), "the backend is not autostarted");
	zassert_ok(log_backend_is_ready(ext), "the backend reports itself not ready");

	/* Only the text format exists here: the other format ids belong to
	 * formatters this backend does not implement.
	 */
	zassert_ok(log_backend_format_set(ext, LOG_OUTPUT_TEXT), "text format rejected");

	/* log_backend_format_set() rejects a format whose formatter is not
	 * linked with -EINVAL of its own, so the backend's answer needs the
	 * direct call.
	 */
	zassert_not_null(ext->api->format_set, "the backend must implement format_set");
	zassert_equal(ext->api->format_set(ext, LOG_OUTPUT_SYST), -ENOTSUP,
		      "a non-text format was accepted");
	zassert_equal(ext->api->format_set(ext, LOG_OUTPUT_DICT), -ENOTSUP,
		      "a non-text format was accepted");
}

ZTEST(extdict_backend, test_every_line_comes_from_the_dictionary)
{
	const struct log_extdict_stats *stats = log_extdict_get_stats();
	uint32_t lookups = stats->fetches + stats->cache_hits;
	uint32_t placeholders = stats->placeholders;
	uint32_t expected = IS_ENABLED(CONFIG_LOG_BACKEND_SKIP_SOURCE) ? 1U : 2U;

	/* The region covers the whole log_strings section, so the format string
	 * and the module name of this line can only have come from the image.
	 */
	LOG_INF("resolved through the dictionary");
	drain_logs();

	assert_parity("dictionary-resolved line");
	zassert_true((stats->fetches + stats->cache_hits) >= (lookups + expected),
		     "only %u lookups for a line that needs %u",
		     (stats->fetches + stats->cache_hits) - lookups, expected);
	zassert_equal(stats->placeholders, placeholders, "%u placeholders on a healthy dictionary",
		      stats->placeholders - placeholders);
}

#else /* EXTDICT_BACKEND_PANIC */

/* --------------------------------------------------------- panic mode ----- */

#define PANIC_CACHED_FMT "panic cached %d"
#define PANIC_FRESH_FMT  "panic fresh %d"

/* Z_LOG_MSG_STR_VAR() gives every LOG_x() *call site* its own copy of the
 * literal in the log_strings section, so two calls with the same text are two
 * different dictionary addresses. Warming the cache and hitting it afterwards
 * therefore has to happen through one call site.
 */
static void log_cached_line(int n)
{
	LOG_INF(PANIC_CACHED_FMT, n);
}

/* log_panic() switches the log core to render every message inline, and the
 * backend's panic() puts the dictionary core into panic mode. Without
 * CONFIG_LOG_EXTDICT_PANIC_FETCH storage is then off limits, so a format string
 * that is already in the RAM cache still renders and one that is not degrades
 * to the placeholder - the console keeps producing bounded lines either way,
 * which is the whole point of the panic path.
 */
ZTEST(extdict_backend, test_panic_keeps_rendering)
{
	uint32_t fresh_addr = dict_addr_of(PANIC_FRESH_FMT);
	char placeholder[32];

	BUILD_ASSERT(CONFIG_LOG_EXTDICT_CACHE_SLOTS > 0,
		     "the panic scenario needs a cache to serve a string from");

	zassert_true(fresh_addr != 0U, "the fresh format string is not in the payload");

	/* Warm the module name and one format string. */
	log_cached_line(1);
	drain_logs();
	assert_contains(ext_cap, "panic cached 1", "before panic");

	capture_reset();
	log_panic();
	capture_take();

	zassert_equal(log_extdict_get_state(), LOG_EXTDICT_READY,
		      "panic must not change a settled state");

	/* From here messages are rendered inline by z_log_msg_post_finalize(). */
	capture_reset();
	log_cached_line(2);
	capture_take();

	assert_contains(ext_cap, "panic cached 2", "cached string after panic");
	assert_absent(ext_cap, "<dict!", "cached string after panic");

	capture_reset();
	LOG_INF(PANIC_FRESH_FMT, 3);
	capture_take();

	snprintk(placeholder, sizeof(placeholder), "<dict!0x%08x>", fresh_addr);

	if (IS_ENABLED(CONFIG_LOG_EXTDICT_PANIC_FETCH)) {
		/* The storage driver was declared panic safe: normal render. */
		assert_contains(ext_cap, "panic fresh 3", "fresh string after panic");
		assert_absent(ext_cap, "<dict!", "fresh string after panic");
	} else {
		assert_contains(ext_cap, placeholder, "fresh string after panic");
		assert_absent(ext_cap, "panic fresh 3", "fresh string after panic");
	}

	zassert_true(ext_len > 0U, "nothing was rendered after panic");
	zassert_true(ext_len < 256U, "the line after panic is not bounded (%zu bytes)", ext_len);
}

#endif /* EXTDICT_BACKEND_PANIC */
