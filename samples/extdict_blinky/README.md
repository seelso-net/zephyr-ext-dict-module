# extdict_blinky

Verbose blinky for the nRF5340 DK that prints **ordinary human-readable log
lines while carrying none of its format strings in the firmware image**.

`CONFIG_LOG_FMT_SECTION_STRIP` diverts the whole `log_strings` section - every
format string, plus the `dict_blinky` module name - to the linker's DEVNULL
region, so it never reaches flash. The same bytes are programmed once into the
`log_dict` partition on the DK's MX25R64 QSPI NOR. At runtime the extdict
backend resolves each `log_source_const_data.name` and each package format
pointer through that partition and renders the line on the device.

The application code is the ~24 log call sites of the reference
dictionary-logging app, unmodified, which is what makes the parity check below
meaningful.

## What it shows

* Format strings and module names living entirely off-chip, in external flash.
* On-device rendering: no host-side decoder, no dictionary JSON on the console.
* Text output identical to a stock text-backend build of the same `main.c`.
* Graceful behaviour when the dictionary is missing or from another build -
  see `LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH` and the banner the backend prints.

## Hardware

nRF5340 DK (`nrf5340dk/nrf5340/cpuapp`). The 8 MiB MX25R64 QSPI NOR is already
enabled by the board devicetree; `boards/nrf5340dk_nrf5340_cpuapp.overlay` only
adds the partition:

| node label            | label string | offset | size     |
|-----------------------|--------------|--------|----------|
| `log_dict_partition`  | `log_dict`   | 0x0    | 0x10000  |

Log output is on **VCOM1 (`/dev/ttyACM1`)** at 115200 8N1 on this DK - VCOM0 is
wired to the network core.

## Build

The sample lives inside the module, so point Zephyr at the module (or add
`extdict` to your `west.yml` `projects:` and drop the flag):

```sh
west build -p always -b nrf5340dk/nrf5340/cpuapp \
    -d build extdict/samples/extdict_blinky \
    -- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict
```

The post-build step (`CONFIG_LOG_EXTDICT_GEN`) writes into `build/zephyr/`:

| file                 | what it is                                                     |
|----------------------|----------------------------------------------------------------|
| `log_dict.bin`       | dictionary image, `doc/format.md` v1                            |
| `log_dict.json`      | manifest: build id, partition device/offset/size, region table   |
| `log_dict.hex`       | the same image at `LOG_EXTDICT_XIP_BASE` + partition offset     |
| `extdict_merged.hex` | `zephyr.hex` + `log_dict.hex` in one file                       |

On the nRF53 `CONFIG_LOG_EXTDICT_XIP_BASE` is `0x10000000`, so with the
partition at offset 0 the dictionary lands at `0x10000000`.

## Provisioning the dictionary

The firmware goes into internal flash the usual way. The dictionary has to get
into the QSPI NOR somehow, and there are two routes. **(a)** is one command and
works on this DK; **(b)** is the one a custom board actually uses.

Whichever you pick, the dictionary is tied to the build that produced it
(`build_id` = FNV-1a-64 of `BUILD_VERSION`). Reflash the firmware, reflash the
dictionary - otherwise the backend prints a mismatch banner, and with
`CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH=y` it prints placeholders instead of
wrong strings.

### (a) One shot: the merged hex

```sh
west flash -d build --hex-file build/zephyr/extdict_merged.hex
```

That single command programs internal flash *and* the QSPI NOR. It works here
because of two things that are both specific to this board and this runner:

1. **The QSPI NOR is memory-mapped.** On the nRF5340 the QSPI XIP window starts
   at `0x10000000`, which is why `CONFIG_LOG_EXTDICT_XIP_BASE` defaults to that
   value on `SOC_SERIES_NRF53` and why `log_dict.hex` can carry an absolute
   address that unambiguously means "QSPI offset 0".
2. **The runner knows what to do with that address.**
   `boards/nordic/nrf5340dk/board.cmake` passes
   `--ext-mem-config-file=.../nrf5340dk_qspi_nrfutil_config.json` to the
   `nrfutil` runner, and `nrf_common.py` checks the hex against the nRF53 XIP
   range `0x10000000-0x1FFFFFFF`; only when the image refers to that range does
   it enable external-memory programming
   (`ext_mem_erase_mode=ERASE_RANGES_TOUCHED_BY_FIRMWARE`). Program a plain
   `zephyr.hex` and the QSPI is left alone.

Neither holds in general. Grep
`zephyr/scripts/west_commands/runners/` for external flash and the only hits
are the Nordic runners and `amebaflash`. On a custom board, a non-Nordic
target, or a SPI NOR that is not memory-mapped at all, `extdict_merged.hex` is
a file nothing can program.

`nrfjprog` works too if you prefer to reflash the dictionary only when it
changes:

```sh
west flash -d build
nrfjprog --program build/zephyr/log_dict.hex --qspisectorerase --verify
```

### (b) Portable: over the shell

Zephyr's flash shell has a `flash load` command that takes raw binary straight
off the shell transport and writes it to a flash device. No runner support, no
memory mapping, no XIP window - just a serial port and a flash driver. This is
the route to use on a custom board.

`provision.conf` is an `EXTRA_CONF_FILE` overlay that adds the shell to this
sample:

```sh
west build -p always -b nrf5340dk/nrf5340/cpuapp -d build \
    extdict/samples/extdict_blinky -- \
    -DEXTRA_ZEPHYR_MODULES=$PWD/extdict \
    -DEXTRA_CONF_FILE=provision.conf
west flash -d build
./scripts/extdict_load.py build/zephyr/log_dict.bin --port /dev/ttyACM1
```

(`extdict_load.py` lives at the module root, `extdict/scripts/`.)

The shell is on the same UART as the log output: **`/dev/ttyACM1` (VCOM1)**,
not `ttyACM0`.

#### The overlay is not optional decoration

`CONFIG_SHELL_LOG_BACKEND` is `default y if LOG` and it `select LOG_OUTPUT`,
while `CONFIG_LOG_FMT_SECTION_STRIP` `depends on !LOG_OUTPUT`. So *turning on
the shell turns off the string strip* - with no error, no visible diff, and a
perfectly valid `log_dict.bin` still landing in `build/zephyr/`. You would
provision a dictionary for an image that still contains every one of its format
strings. `provision.conf` sets `CONFIG_SHELL_LOG_BACKEND=n`, and extdict's
`CMakeLists.txt` prints a configure-time `WARNING` if the strip is off for any
reason. Read it if it appears.

The overlay also sizes the serial backend for a ~15 KB binary burst - most
importantly `CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE=4096`, because the
shell's RX ISR *discards* bytes when the ring is full ("No space in the ring
buffer - consume byte.") and bypass mode has no acknowledgement and no
retransmit. A single lost byte gives you a corrupt dictionary *and* a shell
stuck in bypass waiting for a byte count that will never arrive. Every line in
the file says why it is there.

`extdict_load.py`'s defaults (`--chunk 32 --chunk-delay 0.002`) are deliberately
sized for a target running the stock 64-byte ring buffer, so it works with or
without this overlay. With the overlay's 4096 you can push it much harder -
`--chunk 1024 --chunk-delay 0` - and cut the transfer to about the wire time.

#### What the script does on the wire

Nothing you cannot type by hand - four stock commands from
`zephyr/drivers/flash/flash_shell.c`:

```
uart:~$ flash page_info mx25r6435f@0 0x0
Page for address 0x0:
start offset: 0x0
size: 65536
index: 0
uart:~$ flash erase mx25r6435f@0 0x0 0x10000
Erase success.
uart:~$ flash load mx25r6435f@0 0x0 15616
Send 15616 bytes to complete flash load command
Loading...
<<< 15616 raw bytes, no framing, no escaping >>>
Written chunk 0
Written chunk 1
...
Read all
uart:~$ flash read mx25r6435f@0 0x0 64
00000000: 5a 58 44 31 01 00 40 00  02 00 00 00 2f 6b 8d 41 |ZXD1..@. ..../k.A|
...
```

`ZXD1`, version 1, `header_len` 64, flags bit 1 (payload CRC valid), then the
`build_id` - `doc/format.md` has the rest.

The script picks the device name and the partition offset out of the build's
devicetree (or out of `log_dict.json`, which the post-build step now emits
alongside the image), so on this sample you never type them. `--device` and
`--offset` override.

Four things the flash shell will hold you to:

* **Name the device.** `flash load mx25r64 ...` - with no device argument
  `parse_helper()` falls back to the `zephyr,flash-controller` chosen node,
  which on this board is the SoC's *internal* flash. Both the node label
  (`mx25r64`) and the full DT node name (`mx25r6435f@0`) resolve.
* **Erase first.** `flash load` only calls `flash_write()`; NOR flash will not
  turn 0 bits back into 1s. `flash erase` requires an explicit device name too.
* **Size must be a multiple of the write-block-size**, which is 4 for
  `nordic,qspi-nor`. `log_dict.bin` has no such guarantee, so the loader pads.
  Trailing padding is harmless: lookups are bounded by each region's `len`.
* **The address is a device offset, not a system address.** `log_dict_partition`
  sits at offset 0, so it is `0x0` here - not `0x10000000`. (Addresses are
  parsed as hex regardless of a `0x` prefix; the size is parsed with base 0.)

#### Timing on this sample

The app logs for about 12 s after every reset and the extdict backend writes
those lines with `uart_poll_out()` on the same UART the shell uses, so they
interleave with shell output. Let the run finish - wait for
`=== dict-blinky ... done ===`, or just give it 15 s - before loading. On a
board with a blank dictionary those lines are placeholders; that is expected
and is exactly what you are about to fix.

#### Shipping an image with no shell

`provision.conf` changes the image, so `log_dict.bin` from a provisioning build
is the dictionary *for that provisioning build* - the shell brings its own log
strings. The simple flow is therefore: build with the overlay, flash it, load
its own dictionary, ship that.

If the production image must not carry a shell, do it in three steps: build
both, flash the provisioning image, load the *production* build's
`log_dict.bin`, then `west flash` the production image. That last step only
rewrites internal flash, so the dictionary you just loaded survives and its
`build_id` now matches the image running on top of it. In between, the
provisioning image is sitting on a dictionary that is not its own - if you
reset it before the final flash it will print a build-id mismatch banner. That
is the two builds disagreeing, exactly as designed, not a failed load.

## Expected output

Same shape as the reference app, rendered on the device:

```
*** Booting Zephyr OS build v4.4.0-12086-g86dd2f3b0295 ***
[      8190] <inf> dict_blinky: === dict-blinky v0.4.12 starting (built Aug 18 2026 18:43:56) ===
[      8190] <inf> dict_blinky: kernel 4.4.99 | board 'nrf5340dk' | soc 'nrf5340' | arch 'arm'
[      8191] <inf> dict_blinky: clocks: 32768 Hz hw cycles, 32768 ticks/s -> 30 us per tick
...
[      8194] <inf> dict_blinky: provisioning blob (24 B)
                                53 45 45 4c 53 4f 00 01  de ad be ef ca fe ba be |SEELSO.. ........
                                5a 45 50 48 59 52 34 34                          |ZEPHYR44
[      8196] <dbg> dict_blinky: main: analog snapshot: vdd=3.287 V, vref=0.600 V, die temp=24.65 C, drift=1.250000e-03 ppm
...
[  ...      ] <inf> dict_blinky: === dict-blinky v0.4.12 done, uptime 12xxx ms ===
```

If the partition is blank or unreadable the run still completes, with the
message bodies replaced by placeholders and the source name shown as `?` - the
firmware never dereferences a stripped pointer.

## Parity claim

This sample and a stock text-backend build of the *same* `src/main.c` produce
byte-identical log lines. To check it, build the same sources with the strip
off and the normal backend on:

```sh
west build -p always -b nrf5340dk/nrf5340/cpuapp -d build-text \
    extdict/samples/extdict_blinky -- \
    -DEXTRA_ZEPHYR_MODULES=$PWD/extdict \
    -DCONFIG_LOG_EXTDICT=n -DCONFIG_LOG_BACKEND_UART=y
```

Capture both runs and diff them after masking the fields that are inherently
run-dependent - the leading timestamp, cycle counts, uptimes and the `built
<date> <time>` stamp:

```sh
mask() { sed -E 's/^\[ *[0-9]+\]/[TS]/; s/[0-9]+ (us|cycles|ms)/N \1/g'; }
diff <(mask < extdict.log) <(mask < text.log)
```

Everything else - level tags, module name, argument formatting, float
rendering, hexdump layout, line wrapping - is expected to match exactly. That
is the whole point: the dictionary changes where the strings are stored, not
what gets printed.

## Files

```
samples/extdict_blinky/
  CMakeLists.txt                             project(extdict_blinky)
  prj.conf                                   logging + flash-map + extdict config
  provision.conf                             EXTRA_CONF_FILE overlay: shell +
                                             flash shell, for the portable
                                             'flash load' provisioning route
  sample.yaml                                twister build-only metadata
  boards/nrf5340dk_nrf5340_cpuapp.overlay    log_dict_partition on &mx25r64
  src/main.c                                 ~24 log sites: init, blink loop,
                                             hexdumps, floats
```

### Why no extra Kconfig is needed

`CONFIG_LOG_EXTDICT` itself selects the promptless `LOG_DICTIONARY_DB`
prerequisite of `LOG_FMT_SECTION_STRIP`, so enabling the module plus the
partition really is the whole integration.

`provision.conf` is not part of that integration - it is an overlay for the
*provisioning* build only, and everything in it is there to make the shell
coexist with the strip and survive a 15 KB binary burst. If you provision the
merged hex, you never build with it.
