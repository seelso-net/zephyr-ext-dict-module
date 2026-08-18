/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: Apache-2.0
 *
 * (Apache-2.0 rather than the module's MIT OR Apache-2.0: this file is a
 * derivative work of Apache-2.0 code, so the Apache-2.0 option is the only
 * one available for it. Taking the whole module under Apache-2.0 therefore
 * gives a uniform license across every file.)
 *
 * Portions of the text formatting in this file (timestamp_print(),
 * color_print(), the prefix field order and the hexdump block layout) are
 * derived from Zephyr's subsys/logging/log_output.c and the backend structure
 * follows subsys/logging/backends/log_backend_uart.c:
 *
 *   Copyright (c) 2018 Nordic Semiconductor ASA
 *   SPDX-License-Identifier: Apache-2.0
 *
 * Those portions remain under Apache-2.0; see LICENSE.Apache-2.0. They were
 * ported rather than linked because CONFIG_LOG_FMT_SECTION_STRIP depends on
 * !LOG_OUTPUT, which excludes log_output.c from the build, and modified to
 * resolve strings through the external dictionary.
 */

/**
 * @file
 * @brief Deferred-mode text log backend rendering through the dictionary.
 *
 * Produces the same lines as the standard UART text backend, but every string
 * that CONFIG_LOG_FMT_SECTION_STRIP removed from the image (format strings and
 * module names) is fetched from external flash first.
 *
 * The formatting code below is a port of subsys/logging/log_output.c. It has to
 * be duplicated because LOG_FMT_SECTION_STRIP depends on !LOG_OUTPUT, so
 * log_output.c is not compiled in a build that uses this module. Keep the
 * snippets in sync with log_output.c when updating Zephyr.
 *
 * v1 limitation: only the format string of a package is resolved through the
 * dictionary. A %s argument pointing into the stripped section (which only
 * happens if application code passes the address of a log_strings entry as an
 * argument) is dereferenced by cbpprintf() and faults, exactly like a bogus
 * pointer passed to %s does upstream. Ordinary string literals used as %s
 * arguments live in .rodata, are present in the image, and are fine.
 */

#include <ctype.h>
#include <errno.h>
#include <string.h>

#include <zephyr/kernel.h>
#include <zephyr/device.h>
#include <zephyr/drivers/uart.h>
#include <zephyr/logging/log_backend.h>
#include <zephyr/logging/log_core.h>
#include <zephyr/logging/log_ctrl.h>
#include <zephyr/logging/log_internal.h>
#include <zephyr/logging/log_msg.h>
#include <zephyr/sys/__assert.h>
#include <zephyr/sys/cbprintf.h>
#include <zephyr/sys/iterable_sections.h>
#include <zephyr/sys/util.h>

#include <zephyr_extdict/log_extdict.h>

/* Device selection, same rule as log_backend_uart.c: the zephyr,log-uart chosen
 * node when present (first entry of its 'uarts' phandle array - this backend is
 * a single instance and does not fan out), the zephyr,console otherwise.
 */
#if DT_HAS_CHOSEN(zephyr_log_uart)
#define EXTDICT_UART_NODE DT_PHANDLE_BY_IDX(DT_CHOSEN(zephyr_log_uart), uarts, 0)
#elif DT_HAS_CHOSEN(zephyr_console)
#define EXTDICT_UART_NODE DT_CHOSEN(zephyr_console)
#else
#error "LOG_EXTDICT_BACKEND: no zephyr,log-uart or zephyr,console chosen node"
#endif

/* The stock CONFIG_LOG_BACKEND_SHOW_COLOR defaults off unless one of a
 * hardcoded list of in-tree backends is enabled, so this backend carries its
 * own switch with the parity-preserving default. CONFIG_LOG_INFO_COLOR_GREEN
 * and CONFIG_LOG_DBG_COLOR_BLUE are honoured when set (both default n).
 */
#define EXTDICT_COLORS IS_ENABLED(CONFIG_LOG_EXTDICT_BACKEND_SHOW_COLOR)

/* CONFIG_LOG_BACKEND_FORMAT_TIMESTAMP depends on
 * LOG_BACKEND_SUPPORTS_FORMAT_TIMESTAMP, which only in-tree backends select, so
 * it can never be y here either: the formatted "[hh:mm:ss.mmm,uuu] " stamp of
 * log_output.c is hard-defaulted. The other members of the
 * LOG_BACKEND_FORMAT_TIMESTAMP_MODE choice (linux/date/iso8601/custom) are not
 * reproduced.
 */
#define EXTDICT_FORMAT_TIMESTAMP 1

#define EXTDICT_SHOW_TIMESTAMP IS_ENABLED(CONFIG_LOG_BACKEND_SHOW_TIMESTAMP)
#define EXTDICT_SHOW_LEVEL     IS_ENABLED(CONFIG_LOG_BACKEND_SHOW_LEVEL)
#define EXTDICT_SKIP_SOURCE    IS_ENABLED(CONFIG_LOG_BACKEND_SKIP_SOURCE)

#define LOG_COLOR_CODE_DEFAULT "\x1B[0m"
#define LOG_COLOR_CODE_RED     "\x1B[1;31m"
#define LOG_COLOR_CODE_GREEN   "\x1B[1;32m"
#define LOG_COLOR_CODE_YELLOW  "\x1B[1;33m"
#define LOG_COLOR_CODE_BLUE    "\x1B[1;34m"

#define HEXDUMP_BYTES_IN_LINE 16

/* Only the text format is supported (LOG_OUTPUT_TEXT, which lives in the
 * unavailable log_output.h).
 */
#define EXTDICT_FORMAT_TEXT 0

/* Source names are fetched into this buffer; longer ones truncate. */
#define EXTDICT_SRC_BUF_SIZE CONFIG_LOG_EXTDICT_BACKEND_SRC_BUF_SIZE

/* Bytes of the raw package dumped when a format string cannot be fetched. */
#define EXTDICT_PLACEHOLDER_HEX_BYTES 16

/* Retry log_extdict_init() only every N-th message while storage keeps
 * failing, so a broken bus is not hammered once per log line.
 */
#define EXTDICT_INIT_RETRY_PERIOD 16

static const struct device *const uart_dev = DEVICE_DT_GET(EXTDICT_UART_NODE);

static const char *const severity[] = {
	NULL,
	"err",
	"wrn",
	"inf",
	"dbg"
};

static const char *const colors[] = {
	NULL,
	EXTDICT_COLORS ? LOG_COLOR_CODE_RED : NULL,                            /* err */
	EXTDICT_COLORS ? LOG_COLOR_CODE_YELLOW : NULL,                         /* wrn */
	IS_ENABLED(CONFIG_LOG_INFO_COLOR_GREEN) ? LOG_COLOR_CODE_GREEN : NULL, /* inf */
	IS_ENABLED(CONFIG_LOG_DBG_COLOR_BLUE) ? LOG_COLOR_CODE_BLUE : NULL,    /* dbg */
};

static const char hex_digits[] = "0123456789abcdef";

/* All state is static: no allocation, single (logging thread) context. */
static uint8_t line_buf[CONFIG_LOG_EXTDICT_BACKEND_LINE_BUF_SIZE];
static size_t line_len;

static uint8_t pkg_buf[CONFIG_LOG_EXTDICT_PKG_BUF_SIZE] __aligned(CBPRINTF_PACKAGE_ALIGNMENT);
static char fmt_buf[CONFIG_LOG_EXTDICT_FMT_BUF_SIZE];
static char src_buf[EXTDICT_SRC_BUF_SIZE];

static uint32_t freq;
static log_timestamp_t timestamp_div;

static bool dev_ready;
static bool dict_settled;
static uint32_t init_attempts;
static uint32_t msgs_since_attempt;
static volatile bool in_panic;

/* Lines that had to be rendered as a placeholder because the dictionary could
 * not serve the format string. The core's own counters are separate; this one
 * is backend-local and meant for a debugger or a future shell command.
 */
static uint32_t render_placeholders;

/* Output path ------------------------------------------------------------- */

static void out_flush(void)
{
	if (line_len == 0U) {
		return;
	}

	if (dev_ready) {
		for (size_t i = 0; i < line_len; i++) {
			uart_poll_out(uart_dev, line_buf[i]);
		}
	}

	line_len = 0U;
}

static void out_byte(uint8_t c)
{
	if (line_len == sizeof(line_buf)) {
		out_flush();
	}

	line_buf[line_len++] = c;
}

/* cbprintf_cb compatible sink. */
static int out_cb(int c, void *ctx)
{
	ARG_UNUSED(ctx);

	out_byte((uint8_t)c);

	return 0;
}

/* printk() semantics: a newline is preceded by a carriage return (the
 * cr_out_func() of log_output.c).
 */
static int out_cr_cb(int c, void *ctx)
{
	ARG_UNUSED(ctx);

	if (c == (int)'\n') {
		out_byte((uint8_t)'\r');
	}

	out_byte((uint8_t)c);

	return 0;
}

static void out_str(const char *str)
{
	while (*str != '\0') {
		out_byte((uint8_t)*str++);
	}
}

static int __printf_like(1, 2) out_fmt(const char *fmt, ...)
{
	va_list args;
	int length;

	va_start(args, fmt);
	length = cbvprintf(out_cb, NULL, fmt, args);
	va_end(args);

	return length;
}

static void newline_print(void)
{
	if (IS_ENABLED(CONFIG_LOG_BACKEND_CRLF_NONE)) {
		return;
	}

	if (IS_ENABLED(CONFIG_LOG_BACKEND_CRLF_LFONLY)) {
		out_str("\n");
	} else {
		out_str("\r\n");
	}
}

/* Prefix ------------------------------------------------------------------ */

/* Ported from log_core.c: the frequency handed to log_set_timestamp_func() for
 * the default timestamp source, reduced the way log_output_timestamp_freq_set()
 * reduces it. That helper lives in log_output.c and is not available here, and
 * nothing notifies backends about log_set_timestamp_func() calls, so an
 * application-supplied timestamp source with a different frequency is not
 * tracked.
 */
static void timestamp_freq_init(void)
{
	uint32_t frequency;

	if (IS_ENABLED(CONFIG_LOG_TIMESTAMP_USE_REALTIME)) {
		frequency = 1000U;
	} else if (sys_clock_hw_cycles_per_sec() > 1000000) {
		frequency = 1000U;
	} else {
		frequency = IS_ENABLED(CONFIG_LOG_TIMESTAMP_64BIT) ?
			CONFIG_SYS_CLOCK_TICKS_PER_SEC : sys_clock_hw_cycles_per_sec();
	}

	timestamp_div = 1U;
	/* There is no point to have frequency higher than 1MHz (ns are not
	 * printed) and too high frequency leads to overflows in calculations.
	 */
	while (frequency > 1000000) {
		frequency /= 2U;
		timestamp_div *= 2U;
	}

	freq = frequency;
}

static int timestamp_print(log_timestamp_t timestamp)
{
	int length;

	if (!EXTDICT_FORMAT_TIMESTAMP || freq == 0U) {
#ifndef CONFIG_LOG_TIMESTAMP_64BIT
		length = out_fmt("[%010lu] ", (unsigned long)timestamp);
#else
		length = out_fmt("[%020llu] ", (unsigned long long)timestamp);
#endif
	} else {
#ifndef CONFIG_LOG_TIMESTAMP_64BIT
		uint32_t total_seconds;
#else
		uint64_t total_seconds;
#endif
		uint32_t remainder;
		uint32_t seconds;
		uint32_t hours;
		uint32_t mins;
		uint32_t ms;
		uint32_t us;

		timestamp /= timestamp_div;
		total_seconds = timestamp / freq;

		remainder = timestamp % freq;
		ms = (remainder * 1000U) / freq;
		us = (1000 * (remainder * 1000U - (ms * freq))) / freq;

		seconds = total_seconds;
		hours = seconds / 3600U;
		seconds -= hours * 3600U;
		mins = seconds / 60U;
		seconds -= mins * 60U;

		length = out_fmt("[%02u:%02u:%02u.%03u,%03u] ", hours, mins, seconds, ms, us);
	}

	return length;
}

static void color_print(bool start, uint8_t level)
{
	const char *log_color;

	if (!EXTDICT_COLORS) {
		return;
	}

	log_color = (start && (colors[level] != NULL)) ? colors[level] : LOG_COLOR_CODE_DEFAULT;
	out_str(log_color);
}

/* Resolve the source name through the dictionary. Returns a pointer to @p buf
 * or a literal; never NULL.
 */
static const char *source_name_get(uint8_t domain, int16_t source_id, char *buf, size_t buflen)
{
	const struct log_source_const_data *src;

	/* Remote domains keep their names in the link, not in this image. */
	if ((source_id < 0) || !z_log_is_local_domain(domain) ||
	    ((uint32_t)source_id >= log_src_cnt_get(domain))) {
		return "?";
	}

	/* Under CONFIG_LOG_FMT_SECTION_STRIP .name points into the stripped
	 * section and must not be dereferenced - log_extdict_get_str() fetches
	 * it. log_msg_get_source_id() already normalized the runtime-filtering
	 * (log_dynamic) index, which is the log_const index as well.
	 */
	src = &TYPE_SECTION_START(log_const)[source_id];

	if (log_extdict_get_str((uintptr_t)src->name, buf, buflen) < 0) {
		return "?";
	}

	return buf;
}

static uint32_t prefix_print(struct log_msg *msg, uint8_t level, uint8_t domain)
{
	uint32_t length = 0U;
	const char *tag = z_log_get_tag();

	if (tag != NULL) {
		length += (uint32_t)out_fmt("%s ", tag);
	}

	if (EXTDICT_SHOW_TIMESTAMP) {
		length += (uint32_t)timestamp_print(log_msg_get_timestamp(msg));
	}

	/* Colors start after the timestamp, and the escape sequences are not
	 * part of the prefix length (log_output.c does the same).
	 */
	color_print(true, level);

	if (EXTDICT_SHOW_LEVEL) {
		length += (uint32_t)out_fmt("<%s> ", severity[level]);
	}

	if (IS_ENABLED(CONFIG_LOG_THREAD_ID_PREFIX)) {
		k_tid_t tid = (k_tid_t)log_msg_get_tid(msg);

		if (tid == NULL) {
			length += (uint32_t)out_fmt("[irq] ");
		} else if (IS_ENABLED(CONFIG_THREAD_NAME)) {
			length += (uint32_t)out_fmt("[%3d %s] ", k_thread_priority_get(tid),
						    k_thread_name_get(tid));
		} else {
			length += (uint32_t)out_fmt("[%3d %p] ", k_thread_priority_get(tid),
						    (void *)tid);
		}
	}

	/* No "[core %d] " field: log_output.c prints it only when the backend
	 * passes LOG_OUTPUT_FLAG_CORE, which no UART-class backend does.
	 */

	if (IS_ENABLED(CONFIG_LOG_DOMAIN_NAME_PREFIX)) {
		/* Domain names are Kconfig/link strings, never dictionary ones. */
		length += (uint32_t)out_fmt("%s/", log_domain_name_get(domain));
	}

	if (!EXTDICT_SKIP_SOURCE) {
		const char *source = source_name_get(domain, log_msg_get_source_id(msg),
						     src_buf, sizeof(src_buf));

		length += (uint32_t)out_fmt(((1 << level) & LOG_FUNCTION_PREFIX_MASK) ?
					    "%s." : "%s: ", source);
	}

	return length;
}

static void postfix_print(uint8_t level)
{
	color_print(false, level);
	newline_print();
}

/* Hexdump ----------------------------------------------------------------- */

static void hexdump_line_print(const uint8_t *data, uint32_t length, uint32_t prefix_offset)
{
	newline_print();

	for (uint32_t i = 0U; i < prefix_offset; i++) {
		out_byte((uint8_t)' ');
	}

	for (uint32_t i = 0U; i < HEXDUMP_BYTES_IN_LINE; i++) {
		if (i > 0U && !(i % 8U)) {
			out_byte((uint8_t)' ');
		}

		if (i < length) {
			out_byte((uint8_t)hex_digits[data[i] >> 4]);
			out_byte((uint8_t)hex_digits[data[i] & 0x0FU]);
			out_byte((uint8_t)' ');
		} else {
			out_str("   ");
		}
	}

	out_byte((uint8_t)'|');

	for (uint32_t i = 0U; i < HEXDUMP_BYTES_IN_LINE; i++) {
		if (i > 0U && !(i % 8U)) {
			out_byte((uint8_t)' ');
		}

		if (i < length) {
			unsigned char c = (unsigned char)data[i];

			out_byte(isprint((int)c) != 0 ? (uint8_t)c : (uint8_t)'.');
		} else {
			out_byte((uint8_t)' ');
		}
	}
}

static void hexdump_print(const uint8_t *data, uint32_t len, uint32_t prefix_offset)
{
	uint32_t length;

	do {
		length = MIN(len, HEXDUMP_BYTES_IN_LINE);

		hexdump_line_print(data, length, prefix_offset);
		data += length;
		len -= length;
	} while (len);
}

/* Package rendering ------------------------------------------------------- */

static void placeholder_print(const uint8_t *pkg, size_t plen, uintptr_t fmt)
{
	size_t n = MIN(plen, (size_t)EXTDICT_PLACEHOLDER_HEX_BYTES);

	render_placeholders++;

	out_fmt("<dict!0x%08x>", (uint32_t)fmt);

	for (size_t i = 0; i < n; i++) {
		out_byte((uint8_t)' ');
		out_byte((uint8_t)hex_digits[pkg[i] >> 4]);
		out_byte((uint8_t)hex_digits[pkg[i] & 0x0FU]);
	}

	if (n < plen) {
		out_str("..");
	}
}

/* A fetch bounded by CONFIG_LOG_EXTDICT_FMT_BUF_SIZE (or by the region end)
 * can cut the string inside a conversion specifier; cbvprintf() consumes the
 * specifier character unconditionally and a trailing "%d" cut to "%" would
 * make it walk past the buffer. Cutting at the opening '%' of an unterminated
 * conversion keeps every truncation safe. O(len), only runs on fetched strings.
 */
static void fmt_sanitize(char *fmt)
{
	char *conv_start = NULL;
	bool in_conv = false;

	for (char *p = fmt; *p != '\0'; p++) {
		if (!in_conv) {
			if (*p == '%') {
				in_conv = true;
				conv_start = p;
			}
			continue;
		}

		if (*p == '%' && conv_start == (p - 1)) {
			/* literal "%%" */
			in_conv = false;
			continue;
		}

		if (strchr("diouxXeEfFgGaAcspn", *p) != NULL) {
			in_conv = false;
		}
	}

	if (in_conv) {
		*conv_start = '\0';
	}
}

/* Copy the package, resolve its format string and hand it to cbpprintf(). The
 * copy is mandatory: cbpprintf() patches appended string pointers in place and
 * the format pointer has to be replaced by the fetched one.
 */
static void package_print(const uint8_t *pkg, size_t plen, cbprintf_cb cb)
{
	/* [u32 desc][fmt ptr][args...][appended strings]; the fmt pointer is
	 * the second word of a 32-bit build without package creation flags.
	 */
	struct cbprintf_package_hdr_ext *hdr;
	uintptr_t fmt;
	int err;

	if (plen > sizeof(pkg_buf)) {
		render_placeholders++;
		out_fmt("<extdict: %u byte package exceeds %u byte buffer>", (uint32_t)plen,
			(uint32_t)sizeof(pkg_buf));
		return;
	}

	if (plen < sizeof(struct cbprintf_package_hdr_ext)) {
		render_placeholders++;
		out_fmt("<extdict: truncated %u byte package>", (uint32_t)plen);
		return;
	}

	memcpy(pkg_buf, pkg, plen);
	hdr = (struct cbprintf_package_hdr_ext *)pkg_buf;
	fmt = (uintptr_t)hdr->fmt;

	if (log_extdict_addr_in_dict(fmt)) {
		if (log_extdict_get_str(fmt, fmt_buf, sizeof(fmt_buf)) < 0) {
			placeholder_print(pkg, plen, fmt);
			return;
		}

		fmt_sanitize(fmt_buf);
		hdr->fmt = fmt_buf;
	}
	/* Otherwise the format string is a normal, readable pointer: platforms
	 * without CONFIG_LOG_FMT_SECTION_STRIP pass the package through.
	 */

	err = cbpprintf(cb, NULL, pkg_buf);
	if (err < 0) {
		render_placeholders++;
		out_fmt("<extdict: render error %d>", err);
	}
}

/* Dictionary bring-up ----------------------------------------------------- */

static const char *state_str(enum log_extdict_state state)
{
	switch (state) {
	case LOG_EXTDICT_READY:
		return "ready";
	case LOG_EXTDICT_NO_DICT:
		return "missing";
	case LOG_EXTDICT_MISMATCH:
		return "build mismatch";
	case LOG_EXTDICT_IO_ERROR:
		return "i/o error";
	default:
		return "uninitialized";
	}
}

/* 64-bit values are printed as two 32-bit halves so that the line does not
 * depend on CONFIG_CBPRINTF_FULL_INTEGRAL.
 */
static void banner_print(enum log_extdict_state state)
{
	uint64_t id = log_extdict_build_id();
	uint64_t expected = log_extdict_expected_build_id();

	out_fmt("extdict: dictionary %s, build '%s' id 0x%08x%08x, expected 0x%08x%08x",
		state_str(state), log_extdict_build_str(),
		(uint32_t)(id >> 32), (uint32_t)id,
		(uint32_t)(expected >> 32), (uint32_t)expected);
	newline_print();
	out_flush();
}

static void dict_ensure_init(void)
{
	enum log_extdict_state state;

	if (dict_settled) {
		return;
	}

	/* In panic mode storage is off limits unless the driver was declared
	 * panic-safe; lookups are then served from the cache alone.
	 */
	if (in_panic && !IS_ENABLED(CONFIG_LOG_EXTDICT_PANIC_FETCH)) {
		return;
	}

	if (init_attempts != 0U) {
		if (++msgs_since_attempt < EXTDICT_INIT_RETRY_PERIOD) {
			return;
		}
	}

	msgs_since_attempt = 0U;
	init_attempts++;

	(void)log_extdict_init();
	state = log_extdict_get_state();

	if ((state == LOG_EXTDICT_READY) || (state == LOG_EXTDICT_MISMATCH) ||
	    (state == LOG_EXTDICT_NO_DICT)) {
		dict_settled = true;
		banner_print(state);
	}
}

/* Backend API ------------------------------------------------------------- */

static void process(const struct log_backend *const backend, union log_msg_generic *msg_generic)
{
	struct log_msg *msg = &msg_generic->log;
	uint8_t level = log_msg_get_level(msg);
	uint8_t domain = log_msg_get_domain(msg);
	bool raw_string = (level == LOG_LEVEL_INTERNAL_RAW_STRING);
	uint32_t prefix_offset = 0U;
	cbprintf_cb cb = out_cb;
	uint8_t *package;
	uint8_t *data;
	size_t plen;
	size_t dlen;

	ARG_UNUSED(backend);

	__ASSERT_NO_MSG(level <= LOG_LEVEL_DBG);

	if (freq == 0U) {
		timestamp_freq_init();
	}

	dict_ensure_init();

	package = log_msg_get_package(msg, &plen);
	data = log_msg_get_data(msg, &dlen);

	if (!raw_string) {
		prefix_offset = prefix_print(msg, level, domain);
	} else {
		/* log_output_msg_process() resolves the source to a name string
		 * first, and for a local-domain raw message that name is never
		 * the literal 1 that selects the verbatim sink - the "source
		 * == 1" case only fires in multidomain forwarding. Both
		 * printk() and LOG_RAW() therefore get <CR> before every
		 * newline here, exactly like the stock text backend.
		 */
		cb = out_cr_cb;
	}

	if (plen > 0U) {
		package_print(package, plen, cb);
	}

	if (dlen > 0U) {
		hexdump_print(data, (uint32_t)dlen, prefix_offset);
	}

	if (!raw_string) {
		postfix_print(level);
	}

	out_flush();
}

static void dropped(const struct log_backend *const backend, uint32_t cnt)
{
	ARG_UNUSED(backend);

	cnt = MIN(cnt, 9999);

	if (EXTDICT_COLORS) {
		out_str(LOG_COLOR_CODE_RED);
	}

	/* Wording, count clamp and hardcoded CRLF as in
	 * log_output_dropped_process().
	 */
	out_fmt("--- %d messages dropped ---\r\n", (int)cnt);

	if (EXTDICT_COLORS) {
		out_str(LOG_COLOR_CODE_DEFAULT);
	}

	out_flush();
}

static void panic(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);

	in_panic = true;
	log_extdict_panic();

	/* uart_poll_out() is synchronous, so nothing else has to change. */
	out_flush();
}

static void backend_init(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);

	dev_ready = device_is_ready(uart_dev);
	__ASSERT_NO_MSG(dev_ready);

	timestamp_freq_init();

	/* The dictionary is opened lazily on the first message: the storage
	 * device may not be ready at logging init time.
	 */
}

static int is_ready(const struct log_backend *const backend)
{
	ARG_UNUSED(backend);

	if (!dev_ready) {
		dev_ready = device_is_ready(uart_dev);
	}

	return dev_ready ? 0 : -EBUSY;
}

static int format_set(const struct log_backend *const backend, uint32_t log_type)
{
	ARG_UNUSED(backend);

	return (log_type == EXTDICT_FORMAT_TEXT) ? 0 : -ENOTSUP;
}

static const struct log_backend_api log_backend_extdict_api = {
	.process = process,
	.dropped = dropped,
	.panic = panic,
	.init = backend_init,
	.is_ready = is_ready,
	.format_set = format_set,
};

LOG_BACKEND_DEFINE(log_backend_extdict, log_backend_extdict_api,
		   IS_ENABLED(CONFIG_LOG_EXTDICT_BACKEND_AUTOSTART));
