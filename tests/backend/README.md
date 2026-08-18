# extdict backend tests

Output tests for `src/log_backend_extdict.c`, the deferred-mode text backend.
The backend renders into an emulated UART and the test reads the bytes back, so
every assertion is about the *actual line* that would appear on a console.

```
west build -p always -b native_sim -d build/extdict_backend extdict/tests/backend \
	-- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict && ./build/extdict_backend/zephyr/zephyr.exe
west twister -p native_sim -T extdict/tests/backend -x=EXTRA_ZEPHYR_MODULES=$PWD/extdict
```

The build prints the module's own `CONFIG_LOG_FMT_SECTION_STRIP is NOT set`
warning. That is expected here and is the point of the next section.

## Why the reference backend

`log_backend_extdict.c` is a hand port of `subsys/logging/log_output.c`
(timestamp arithmetic, color codes, prefix field order, hexdump columns): the
strip depends on `!LOG_OUTPUT`, so the upstream formatter cannot be linked in a
real extdict build. A port drifts as Zephyr moves, and "output parity" is the
module's headline claim, so the suite does not describe the expected text - it
*compares against the original*.

`src/main.c` defines a second log backend that feeds the identical
`struct log_msg` to `log_output_msg_process()` and collects the bytes in RAM.
Both backends see the same message, so the timestamp, the source id and the
package are identical by construction and every remaining byte difference is a
formatting difference. `assert_parity()` fails with both strings printed
side by side, control characters escaped.

That comparison can only exist where `LOG_OUTPUT` and the module can be built
together, i.e. where `CONFIG_LOG_FMT_SECTION_STRIP` is *unavailable*:
`LINKER_DEVNULL_SUPPORT` is `default y if CPU_CORTEX_M || (RISCV && !64BIT)`.
native_sim is such a platform, which is why this suite is native_sim only.

## Why the dictionary is still exercised

Without the strip a format-string pointer is an ordinary readable address and
the backend would pass every package through untouched - the dictionary code
would never run. The core, though, resolves an address through a region
whenever `base <= addr < base + len`; it does not care what the address means.

So the suite registers a `CONFIG_LOG_EXTDICT_IO_CUSTOM` reader over an image
whose single region **covers the whole `log_strings` section**, with a payload
that is a byte copy of it. Every format string and every module name of every
rendered line is then fetched through the dictionary - one storage read per
lookup, the RAM cache, the truncation rules, all of it - exactly as on a
stripped target, while parity with `log_output.c` still holds because the
payload is identical to what the linker produced.

One string in the copy is edited:

| | `extdict-probe: RODATA! text n=%d` | `extdict-probe: DICTNRY text n=%d` |
|---|---|---|
| linked image | yes | no |
| dictionary payload | no | yes |

`test_dictionary_text_beats_rodata` logs the linked spelling and asserts the
backend printed `DICTNRY` while the reference backend printed `RODATA!`. That
is the end-to-end proof that the rendered text came out of the image and not
out of memory; without it, everything else in this suite would also pass on a
backend that ignored the dictionary entirely.

## What is asserted

| Test | What it pins |
|---|---|
| `parity_info` | plain `<inf>` line; `[hh:mm:ss.mmm,uuu] ` stamp shape |
| `parity_debug_uses_function_prefix` | `<dbg>` joins module and function with `.`, not `: ` |
| `parity_warning_colors` / `parity_error_colors` | yellow/red start after the timestamp, reset before the line end |
| `parity_argument_types` | `%d %u %x %c %s %p %lld %f`, a read-only and an appended read-write string, in one package |
| `parity_hexdump_layout` | the exact 16-byte hex/ASCII columns, the 8-byte gap, and the indentation under the message text |
| `parity_raw_strings` | `LOG_RAW`/`LOG_PRINTK`: no prefix, no color, `<CR>` before every `<LF>` |
| `parity_tag` | a tag is printed in front of the timestamp |
| `banner_printed_once_with_state` | the exact banner text, its state word and both build ids, emitted exactly once |
| `dictionary_text_beats_rodata` | the fetch path (see above) |
| `long_format_string_truncates_safely` | a fetch cut inside `%d` renders without the dangling conversion and without the argument; a plain cut keeps exactly `FMT_BUF_SIZE - 1` characters |
| `oversized_package_renders_bounded_placeholder` | a 613 byte package becomes a bounded `<extdict: … exceeds 512 byte buffer>` line |
| `unresolvable_address_renders_placeholder` | `<dict!0x…>` carries the real format-string address, followed by 16 hex bytes of the package and `..` |
| `dropped_report` / `dropped_report_from_overflow` | `--- N messages dropped ---`, the 9999 clamp, and the same line when the *log core* reports a real buffer overflow |
| `backend_api_contract` | autostarted, ready, text format accepted, other formats `-ENOTSUP` |
| `every_line_comes_from_the_dictionary` | each rendered line costs a format-string lookup and a module-name lookup, and no placeholder |
| `source_less_message_diverges` | a known divergence, see below |

Most of these end in `assert_parity()` as well, so they pin the whole line and
not just the fragment they are named after.

## Scenarios

`testcase.yaml` builds the same tests under the Kconfig combinations that change
a prefix field or a lookup path: colors off, level colors on, thread prefix,
domain prefix, source skipped, a tag, 64-bit timestamps, LF-only line ends, and
`CONFIG_LOG_EXTDICT_CACHE_SLOTS=0`. Each one is another part of the port pinned
against `log_output.c` rather than against a string written here.

Panic mode gets its own binary (`-DEXTDICT_BACKEND_PANIC=ON`, scenarios
`panic` and `panic_fetch`): `log_panic()` cannot be undone, so it would leak
into every test that ran after it. The panic test warms one format string,
panics, and checks that the cached one still renders while an uncached one
degrades to `<dict!0x…>` - or renders normally with
`CONFIG_LOG_EXTDICT_PANIC_FETCH=y`. `Z_LOG_MSG_STR_VAR()` gives every *call
site* its own copy of the literal in `log_strings`, so warming and hitting the
cache has to go through one call site; the test does that through a helper.

## Configuration notes

- `CONFIG_LOG_PROCESS_THREAD=n`: the tests are the only caller of
  `log_process()`, so no line can appear between a `LOG_INF()` and the capture.
- `CONFIG_LOG_PRINTK=n`: otherwise ztest's own report would become log messages
  rendered by the backend under test.
- `CONFIG_LOG_DEFAULT_LEVEL=1`: only this module logs. The kernel emits a debug
  line per thread creation and ztest creates one per test; those would land in
  the captures. `before()` additionally renders and discards anything another
  module queued before a test started.
- `CONFIG_LOG_FAILURE_REPORT_PERIOD=0`: `log_core.c` gates the dropped-message
  report on uptime, which barely advances during a ztest.
- `CONFIG_LOG_BACKEND_SHOW_COLOR` is kept equal to
  `CONFIG_LOG_EXTDICT_BACKEND_SHOW_COLOR` (a `BUILD_ASSERT` enforces it): the
  two backends must be asked for the same colors or the comparison is
  meaningless.

## Known divergence: a message with no source

`test_source_less_message_diverges` records a real difference rather than
hiding it:

    log_output.c              [00:00:00.020,000] <inf> no source here 5
    log_backend_extdict.c     [00:00:00.020,000] <inf> ?: no source here 5

A local-domain message whose source pointer is NULL has no source id.
`log_output_msg_process()` then passes `sname = NULL` and `ids_print()` omits
the field entirely, while `source_name_get()` in the backend returns the
literal `"?"` and `prefix_print()` prints it as a normal source.

No in-tree call site reaches it: the only NULL-source producer is
`z_log_vprintk()`, which uses `LOG_LEVEL_INTERNAL_RAW_STRING` and therefore
prints no prefix at all. Application code calling `z_log_msg_runtime_create()`
directly with a normal level does reach it, which is what the test does.

The test asserts the current behaviour, with a comment saying so, so the suite
stays green while the difference stays visible. **When the backend is fixed -
`source_name_get()` returning NULL for `source_id < 0` and `prefix_print()`
skipping the field, mirroring `ids_print()` - the last assertion fails and the
test body should become `assert_parity("source-less message")`.**

## Second divergence, not reachable

`timestamp_print()` in the backend falls back to the raw `[%010lu] ` stamp when
`freq == 0`; `log_output.c` prints *nothing* in that case
(`timestamp_print()`'s final `else`). Neither can happen: `log_core.c` always
calls `log_set_timestamp_func()` with a non-zero frequency before any backend
runs, and the backend recomputes the same value in `backend_init()` and again on
the first message. There is no way to reach the branch from a test, so it is
noted here rather than asserted.

## Not covered here, and why

- **The string strip itself.** native_sim has no `CONFIG_LINKER_DEVNULL_SUPPORT`,
  so `log_strings` stays in the image. What a stripped target adds is that the
  format pointer is *unmapped*, i.e. the failure mode of a backend that
  dereferences it instead of fetching is a fault rather than wrong text. That
  case is reachable only on hardware (or a Cortex-M/RV32 emulation target).
- **Parity on a stripped target.** It cannot exist even in principle:
  `log_source_name_get()` returns the literal `"unknown"` when
  `CONFIG_LOG_FMT_SECTION_STRIP` is set, so the stock formatter has no source
  names to compare against there. Parity is a property this suite establishes
  where both formatters can see the same strings; the dictionary tests then
  establish that the backend gets those strings from the image.
- **The flash-map reader.** `../core` covers `CONFIG_LOG_EXTDICT_IO_FLASH_MAP`
  against the native_sim flash simulator; this suite always uses its own reader
  because it has to control the payload byte by byte.
- **`is_ready()` returning `-EBUSY`, and output while the UART is not ready.**
  The emulated UART is ready from `PRE_KERNEL_1`, so neither branch can be
  entered.
