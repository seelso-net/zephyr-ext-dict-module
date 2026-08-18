/*
 * Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
 *
 * SPDX-License-Identifier: MIT OR Apache-2.0
 */

/*
 * Verbose blinky used to exercise the extdict on-device dictionary.
 *
 * Every format string below is emitted into the 'log_strings' section, which
 * CONFIG_LOG_FMT_SECTION_STRIP diverts to the DEVNULL region - the strings
 * never reach the firmware image. The extdict backend fetches them back from
 * the log_dict partition in external flash and renders ordinary text on the
 * device, so this file is byte-for-byte the log call sites of the reference
 * dictionary-logging app and must produce identical output.
 */

#include <inttypes.h>
#include <string.h>

#include <zephyr/device.h>
#include <zephyr/devicetree.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/util.h>
#include <zephyr/version.h>

LOG_MODULE_REGISTER(dict_blinky, LOG_LEVEL_DBG);

#define APP_VERSION_MAJOR 0
#define APP_VERSION_MINOR 4
#define APP_VERSION_PATCH 12

#define LED0_NODE DT_ALIAS(led0)
static const struct gpio_dt_spec led = GPIO_DT_SPEC_GET(LED0_NODE, gpios);

#define BLINK_PERIOD_MS 500U
#define BLINK_DUTY_PCT  40U
#define TOTAL_BLINKS    24U
#define REPORT_EVERY    6U
#define DRIFT_BUDGET_US 2500

/* Fake provisioning record, purely so there is something to hexdump. */
static const uint8_t provision_blob[24] = {
	0x53, 0x45, 0x45, 0x4c, 0x53, 0x4f, 0x00, 0x01,
	0xde, 0xad, 0xbe, 0xef, 0xca, 0xfe, 0xba, 0xbe,
	0x5a, 0x45, 0x50, 0x48, 0x59, 0x52, 0x34, 0x34,
};

/* Rolling "sensor frame" refreshed each report interval. */
static uint8_t frame[16];

static uint32_t cyc_to_us(uint32_t cycles)
{
	return (uint32_t)k_cyc_to_us_floor64(cycles);
}

int main(void)
{
	const uint32_t t_boot = k_cycle_get_32();
	const uint32_t hw_hz = sys_clock_hw_cycles_per_sec();
	uint32_t on_total_ms = 0U;
	uint32_t off_total_ms = 0U;
	int32_t drift_us = 0;
	int ret;

	/* ---------------- startup / init ---------------- */

	/*  1 */
	LOG_INF("=== dict-blinky v%u.%u.%u starting (built %s %s) ===",
		APP_VERSION_MAJOR, APP_VERSION_MINOR, APP_VERSION_PATCH,
		(const char *)__DATE__, (const char *)__TIME__);

	/*  2 */
	LOG_INF("kernel %s | board '%s' | soc '%s' | arch '%s'",
		(const char *)KERNEL_VERSION_STRING, (const char *)CONFIG_BOARD,
		(const char *)CONFIG_SOC, (const char *)CONFIG_ARCH);

	/*  3 */
	LOG_INF("clocks: %u Hz hw cycles, %d ticks/s -> %u us per tick",
		hw_hz, (int)CONFIG_SYS_CLOCK_TICKS_PER_SEC,
		(uint32_t)(1000000U / CONFIG_SYS_CLOCK_TICKS_PER_SEC));

	/*  4 */
	LOG_INF("memory: sram %u KiB @ 0x%08x, flash %u KiB, main stack %u B",
		(uint32_t)CONFIG_SRAM_SIZE, (uint32_t)CONFIG_SRAM_BASE_ADDRESS,
		(uint32_t)CONFIG_FLASH_SIZE, (uint32_t)CONFIG_MAIN_STACK_SIZE);

	/*  5 */
	LOG_DBG("logging: deferred=%d buffer=%u B printk_routed=%d level=%d",
		(int)IS_ENABLED(CONFIG_LOG_MODE_DEFERRED),
		(uint32_t)CONFIG_LOG_BUFFER_SIZE,
		(int)IS_ENABLED(CONFIG_LOG_PRINTK), (int)CONFIG_LOG_DEFAULT_LEVEL);

	/*  6 */
	LOG_DBG("boot: entered main at %" PRId64 " ms uptime, %u cycles since reset",
		k_uptime_get(), t_boot);

	/*  7 */
	LOG_INF("led0 binding: device '%s' pin %u dt_flags 0x%02x node '%s'",
		(const char *)led.port->name, (uint32_t)led.pin,
		(uint32_t)led.dt_flags, (const char *)DT_NODE_FULL_NAME(LED0_NODE));

	if (!gpio_is_ready_dt(&led)) {
		/*  8a */
		LOG_ERR("gpio device '%s' NOT ready - aborting after %u us",
			(const char *)led.port->name, cyc_to_us(k_cycle_get_32() - t_boot));
		return -ENODEV;
	}

	/*  8b */
	LOG_INF("gpio device '%s' ready after %u us", (const char *)led.port->name,
		cyc_to_us(k_cycle_get_32() - t_boot));

	ret = gpio_pin_configure_dt(&led, GPIO_OUTPUT_ACTIVE);
	if (ret < 0) {
		/*  9a */
		LOG_ERR("gpio_pin_configure_dt(pin %u) failed: ret=%d (%s)",
			(uint32_t)led.pin, ret, (const char *)"see errno.h");
		return ret;
	}

	/*  9b */
	LOG_DBG("gpio_pin_configure_dt(pin %u, OUTPUT_ACTIVE) -> ret=%d, took %u us",
		(uint32_t)led.pin, ret, cyc_to_us(k_cycle_get_32() - t_boot));

	/* 10 */
	LOG_HEXDUMP_INF(provision_blob, sizeof(provision_blob),
			"provisioning blob (24 B)");

	/* 11 */
	LOG_INF("blink plan: period %u ms, duty %u%% (on %u ms / off %u ms), %u cycles",
		BLINK_PERIOD_MS, BLINK_DUTY_PCT,
		(BLINK_PERIOD_MS * BLINK_DUTY_PCT) / 100U,
		BLINK_PERIOD_MS - (BLINK_PERIOD_MS * BLINK_DUTY_PCT) / 100U,
		TOTAL_BLINKS);

	/* 12 */
	LOG_INF("estimated runtime %u.%03u s, reporting every %u blinks",
		(TOTAL_BLINKS * BLINK_PERIOD_MS) / 1000U,
		(TOTAL_BLINKS * BLINK_PERIOD_MS) % 1000U, REPORT_EVERY);

	/* 13 */
	LOG_DBG("analog snapshot: vdd=%.3f V, vref=%.3f V, die temp=%.2f C, drift=%e ppm",
		3.287, 0.600, 24.65, 1.25e-3);

	/* 14 */
	LOG_WRN("watchdog disabled in this build - '%s' is %s, budget %d us not enforced",
		(const char *)"CONFIG_WDT_DISABLE_AT_BOOT", (const char *)"y",
		DRIFT_BUDGET_US);

	/* 15 */
	LOG_INF("init complete in %u us (%u cycles); handing over to blink loop @ %p",
		cyc_to_us(k_cycle_get_32() - t_boot), k_cycle_get_32() - t_boot,
		(void *)&led);

	/* ---------------- blink loop ---------------- */

	for (uint32_t n = 1U; n <= TOTAL_BLINKS; n++) {
		const uint32_t on_ms = (BLINK_PERIOD_MS * BLINK_DUTY_PCT) / 100U;
		const uint32_t off_ms = BLINK_PERIOD_MS - on_ms;
		const uint32_t t_edge = k_cycle_get_32();

		ret = gpio_pin_set_dt(&led, 1);
		/* 16 */
		LOG_DBG("blink %u/%u: LED=%s pin=%u ret=%d t=%" PRId64 " ms tick=%u",
			n, TOTAL_BLINKS, (const char *)"ON", (uint32_t)led.pin, ret,
			k_uptime_get(), (uint32_t)k_uptime_ticks());
		k_msleep(on_ms);
		on_total_ms += on_ms;

		ret = gpio_pin_set_dt(&led, 0);
		/* 17 */
		LOG_DBG("blink %u/%u: LED=%s pin=%u ret=%d t=%" PRId64 " ms tick=%u",
			n, TOTAL_BLINKS, (const char *)"OFF", (uint32_t)led.pin, ret,
			k_uptime_get(), (uint32_t)k_uptime_ticks());
		k_msleep(off_ms);
		off_total_ms += off_ms;

		drift_us = (int32_t)cyc_to_us(k_cycle_get_32() - t_edge) -
			   (int32_t)(BLINK_PERIOD_MS * 1000U);

		if ((n % REPORT_EVERY) == 0U) {
			const uint32_t total_ms = on_total_ms + off_total_ms;
			const uint32_t avg_x100 = (total_ms * 100U) / n;

			/* 18 */
			LOG_INF("report @ blink %u: on=%u ms off=%u ms total=%u ms "
				"avg period=%u.%02u ms drift=%+d us",
				n, on_total_ms, off_total_ms, total_ms,
				avg_x100 / 100U, avg_x100 % 100U, drift_us);

			for (size_t i = 0U; i < sizeof(frame); i++) {
				frame[i] = (uint8_t)((n * 16U) + i);
			}

			/* 19 */
			LOG_HEXDUMP_DBG(frame, sizeof(frame), "sensor frame snapshot");

			/* 20 */
			LOG_INF("duty check: measured %u.%01u%% vs configured %u%%, "
				"uptime %" PRId64 " ms, heap pool %u B",
				(on_total_ms * 1000U / total_ms) / 10U,
				(on_total_ms * 1000U / total_ms) % 10U,
				BLINK_DUTY_PCT, k_uptime_get(),
				(uint32_t)CONFIG_HEAP_MEM_POOL_SIZE);
		}

		if (drift_us > DRIFT_BUDGET_US) {
			/* 21 */
			LOG_WRN("period drift %+d us exceeds budget %d us at blink %u "
				"(period %u ms, slack %d us)",
				drift_us, DRIFT_BUDGET_US, n, BLINK_PERIOD_MS,
				DRIFT_BUDGET_US - drift_us);
		}

		if (n == (TOTAL_BLINKS / 2U)) {
			/* 22 */
			LOG_ERR("simulated fault 0x%04x on channel %u after %u toggles "
				"(mask 0x%08x, retry %u/%u)",
				0xbad1U, 3U, n * 2U, 0xdeadbeefU, 1U, 3U);
		}
	}

	/* 23 */
	LOG_INF("blink loop finished: %u blinks, on=%u ms, off=%u ms, wall=%u us",
		TOTAL_BLINKS, on_total_ms, off_total_ms,
		cyc_to_us(k_cycle_get_32() - t_boot));

	/* 24 */
	LOG_INF("=== dict-blinky v%u.%u.%u done, uptime %" PRId64 " ms ===",
		APP_VERSION_MAJOR, APP_VERSION_MINOR, APP_VERSION_PATCH,
		k_uptime_get());

	return 0;
}
