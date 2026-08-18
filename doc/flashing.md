<!--
Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
SPDX-License-Identifier: MIT OR Apache-2.0
-->

# Getting the dictionary into the device

The build produces `build/zephyr/log_dict.bin` - the bytes the device expects to
find at offset 0 of the flash area behind `log_dict_partition`. Everything in
this document is about moving those bytes there.

| build output | what it is | who needs it |
|---|---|---|
| `log_dict.bin` | the image itself | every route |
| `log_dict.json` | manifest: size, SHA-256, build id, partition offset/size, write alignment, absolute address | host and factory tooling (routes B, C, D) |
| `log_dict.hex` | the image at `XIP_BASE` + partition offset | route A |
| `extdict_merged.hex` | `zephyr.hex` + `log_dict.hex` | route A, one-shot |

The manifest exists so that a flashing tool never has to parse the devicetree
or `.config`: `placement.partition_offset`, `placement.partition_size`,
`placement.write_alignment`, `image.size` and `image.sha256` are all it needs.
Consumers must check `manifest_version` and ignore unknown keys. `doc/tooling.md`
is the full schema and integration reference; this document picks a route and
gives the commands.

Three facts shape every route:

* **The image is position-independent within its partition.** Nothing in it
  encodes a flash address: the reader opens the flash area and reads at
  area-relative offsets (`flash_area_read()` in `src/log_extdict_core.c`), and
  the region table's `file_off` is relative to the start of the image. Move the
  partition, change nothing in the image. Only `log_dict.hex` bakes in an
  absolute programming address (`CONFIG_LOG_EXTDICT_XIP_BASE` + the partition
  offset), and only for the benefit of hex-oriented programmers.
* **The image is bound to one firmware build.** `build_id` is FNV-1a-64 of
  `BUILD_VERSION` and the region table carries the link-time base/len of
  `log_strings` (`doc/format.md`). Reflash the firmware, reprovision the
  dictionary. This is not a one-time factory step unless your firmware is.
* **Trailing bytes are legal.** Sizes come from `payload_len` and the region
  `len` fields, never from the partition size, so padding the transfer up to a
  write-block or page boundary is free. `extdictgen.py --pad-to N` (default 4)
  does exactly that with `0xff`.

## Which route do I need?

Two questions decide it.

1. **Is the dictionary flash reachable by your programmer** - i.e. does the
   debug-probe tool have any concept of "that chip over there", usually by
   accepting an address range that stands for it?
2. **Does your `west flash` runner know how to drive that?**

| Situation | Route |
|---|---|
| Nordic nRF52/nRF53 + QSPI/SPI NOR, board ships an ext-mem config | **A** - merged hex, one `west flash` |
| ST STM32 + external loader (`.stldr`) for your part | **A** - `--extload`, same idea |
| Custom board, any vendor, runner has no external-memory option | **B** - shell `flash load` |
| SPI NOR the programmer has no window for | **B** (A is not available at all) |
| Volume production, board already in a fixture | **C** - program the NOR directly |
| Field units, dictionary must follow an OTA firmware update | **D** - the app writes it |
| Storage that is not a Zephyr flash device (EEPROM, FS file, host-backed) | **D** with `log_extdict_set_io()` |
| Bring-up only: partition on *internal* flash | any runner, plain `west flash` - but this saves no flash and is only useful to prove the plumbing |

**Route A is vendor-specific.** In upstream Zephyr today only two vendor
families expose external non-volatile memory through a runner: Nordic
(`nrfutil --ext-mem-config-file`, `nrfjprog --qspiini`) and ST
(`stm32cubeprogrammer`/`stlink_gdbserver` `--extload`). A grep of
`scripts/west_commands/runners/` finds nothing else - `amebaflash.py` matches a
search for "external" only because it lazily loads an external *Python module*
(`amebaflash.py:19`). If you are not on one of those two families, or your board
does not ship the vendor's memory description, route A does not exist for you.

**Route B is the portable default.** Zephyr's flash shell can take the image
over the same UART you already use for the console, on any target with a flash
driver, with no debugger attached.

---

## Route A - memory-mapped programming address + runner support

### When it applies

Your SoC family has a programming address range that the vendor tool
understands as "the external memory", *and* your board tells the runner how to
talk to the chip. This is the nRF5340 DK case that
`samples/extdict_blinky` demonstrates.

Note the phrasing: "memory-mapped" here means *visible to the programmer at an
address*, which is not the same as CPU-executable. The nRF7002 DK is the proof:
its MX25R64 is a `jedec,spi-nor` on `&spi4`
(`boards/nordic/nrf7002dk/nrf5340_cpuapp_common.dtsi:198-201`), so the CPU
cannot read it in place at all and the runtime driver is the generic
`spi_nor.c` - yet `nrf7002dk_spi_nrfutil_config.json` describes the same pins
as a `SPIM0` bus for the programmer's loader firmware, and hex data in the
nRF53 external range is still written correctly.
`CONFIG_LOG_EXTDICT_XIP_BASE` is likewise a *programmer-facing* address:
nothing at runtime uses it, the device only ever does area-relative
`flash_area_read()`. If your programmer has such a window, route A is open even
without XIP; if it does not, no `XIP_BASE` value will save you and the answer is
route B.

### How the address is chosen

`CMakeLists.txt` reads the partition's `reg` offset from the devicetree and
computes

```
hex address = CONFIG_LOG_EXTDICT_XIP_BASE + <log_dict_partition offset>
```

On the nRF53 `LOG_EXTDICT_XIP_BASE` defaults to `0x10000000`, and the sample's
partition is at offset 0, so `log_dict.hex` lands at `0x10000000`.
`CONFIG_LOG_EXTDICT_GEN_MERGED_HEX` then merges it with `zephyr.hex` (overlap is
an error, not a silent win) into `extdict_merged.hex`.

The partition must be a classic `fixed-partitions` child whose `reg` address is
an offset within its flash device. A `zephyr,mapped-partition` node resolves to
an absolute address and would be placed at `XIP_BASE + absolute`, i.e. wrong.

### Commands (nRF5340 DK)

```sh
west build -p always -b nrf5340dk/nrf5340/cpuapp -d build \
    extdict/samples/extdict_blinky -- -DEXTRA_ZEPHYR_MODULES=$PWD/extdict

# firmware + dictionary in one shot
west flash -d build --hex-file build/zephyr/extdict_merged.hex

# or dictionary alone, when only it changed
nrfjprog --program build/zephyr/log_dict.hex --qspisectorerase --verify
```

`west flash` reaches the QSPI because `nrf_common.py` notices that the hex
touches the family's external range - `xip_ranges = {'nrf52': (0x12000000,
0x19FFFFFF), 'nrf53': (0x10000000, 0x1FFFFFFF)}`,
`nrf_common.py:371-382` - and only then sets `ext_mem_erase_mode`
(defaulting to `ERASE_RANGES_TOUCHED_BY_FIRMWARE`). That option is passed to
`nrfutil` as part of the `program` operation
(`nrfutil.py:_append_batch`), while the memory description itself is
prepended as a global option to the batch execution:

```python
# runners/nrfutil.py:165-168
if self.ext_mem_config_file:
    # This needs to be prepended, as it's a global option
    precmd = ['--x-ext-mem-config-file', self.ext_mem_config_file]
```

### What a custom Nordic board must provide

Two files, copied from the DK and edited:

1. **`boards/<vendor>/<board>/support/<board>_qspi_nrfutil_config.json`** - the
   physical description of the part, used by the programmer's own loader
   firmware. The DK's, verbatim:

   ```json
   {
     "firmware_config": { "peripheral": "QSPI" },
     "pins": { "sck": 17, "csn": 18, "io0": 13, "io1": 14, "io2": 15, "io3": 16 },
     "flash_size": 8388608,
     "sck_frequency": 8000000,
     "address_mode": "MODE24BIT",
     "readoc": "READ4IO",
     "writeoc": "PP4IO",
     "pp_size": "PPSIZE256",
     "sck_delay": 128,
     "rx_delay": 2,
     "page_size": 4096
   }
   ```

   For a 2-wire SPI NOR, `nrf7002dk_spi_nrfutil_config.json` is the template:
   `"peripheral": "SPIM0"`, `io2`/`io3` set to `4294967295` (unused), no
   `readoc`/`writeoc`. These values are the *programmer's* view and are
   independent of your devicetree - get the pin numbers, `flash_size` and
   `page_size` right for your board and part, or the write silently goes
   somewhere else or fails.

2. **`board.cmake`** - hand the file to the runner:

   ```cmake
   if(CONFIG_BOARD_MYBOARD_NRF5340_CPUAPP)
     board_runner_args(nrfutil
       "--ext-mem-config-file=${BOARD_DIR}/support/myboard_qspi_nrfutil_config.json")
   endif()

   include(${ZEPHYR_BASE}/boards/common/nrfutil.board.cmake)
   ```

   (`boards/nordic/nrf5340dk/board.cmake:4`, with the same pattern in
   `nrf52840dk`, `nrf7002dk` and `thingy53` - those four are the entire set of
   in-tree boards that do this.)

   For the older `nrfjprog` runner the equivalent is
   `board_runner_args(nrfjprog "--qspiini=<path>.ini")` (`nrfjprog.py:58-59`,
   `113-115`); no in-tree board sets it, so you are on the vendor's
   documentation for the `.ini` format.

### What a custom ST board must provide

`board_runner_args(stm32cubeprogrammer "--extload=<PART>_<BOARD>.stldr")`, where
the `.stldr` must already exist in
`STM32CubeProgrammer/bin/ExternalLoader/` - the runner resolves it there and
passes it as `-el <abs path>` (`stm32cubeprogrammer.py:75-82`). See
`boards/st/b_u585i_iot02a/board.cmake:18` for the shape, and
`boards/ruiside/art_pi/board.cmake:5` for a non-ST board reusing the mechanism
with a vendor-supplied loader for its W25Q64. Writing a new `.stldr` for an
unlisted part is an ST toolchain exercise, not a Zephyr one.

### Failure modes

| Precondition missing | What you see |
|---|---|
| No `--ext-mem-config-file` for the board | `nrfutil` fails the batch, or programs internal flash only and reports success for it; the QSPI stays erased and the device prints `extdict: dictionary missing` |
| Wrong pins/size in the JSON | Programming errors, or a verify failure, or silently written to the wrong offset |
| SoC family outside `xip_ranges` (nRF91, nRF54, ...) | `ext_mem_erase_mode` is never set; the tool sees hex data at an address it has no memory for. `--ext-erase-mode` on its own logs `Option --ext-erase-mode ignored, no parts of the image refer to external memory` (`nrf_common.py:384-386`) |
| Partition declared as `zephyr,mapped-partition` | The hex is placed at `XIP_BASE + absolute address`, far outside the device; either a programming error or a wasted write |
| `--hex-file` forgotten | Firmware flashes, dictionary does not. The console says `extdict: dictionary missing` and every message body renders as a placeholder |

---

## Route B - shell `flash load` (the answer for custom boards)

### When it applies

Always, as long as the target has a flash driver for the dictionary device and
a shell transport. No debugger, no vendor tool, no board support in any runner.
This is the route to design for if you ship your own hardware.

The mechanism is Zephyr's flash shell:

```
flash load [<device>] <address> <size>
```

`cmd_load()` (`drivers/flash/flash_shell.c:727`) validates the size against the
device's write-block size, prints `Send <n> bytes to complete flash load
command`, and calls `set_bypass(sh, bypass_cb)` (`:643`). From that moment the
shell is in bypass mode: raw bytes are handed to `bypass_cb()` (`:665`) without
echo, line editing or command parsing (`subsys/shell/shell.c:1459-1490`).
`bypass_cb()` fills a 256-byte static buffer (`FLASH_LOAD_BUF_MAX`) and calls
`flash_write()` for each full chunk, printing `Written chunk <n>`; the final
partial chunk is flushed and the shell prints `Read all` and leaves bypass mode.

No framing, no encoding, no escaping - the bytes on the wire are the bytes in
flash. And no erase: `flash load` only calls `flash_write()`, so a NOR partition
has to be erased first with `flash erase`.

### Build configuration

`CONFIG_FLASH_SHELL` depends on `SHELL && FLASH_PAGE_LAYOUT`
(`drivers/flash/Kconfig:124-127`). The module ships a worked overlay -
`samples/extdict_blinky/provision.conf` - which is line-by-line commented and
is the file to copy into your own application:

```sh
west build -p always -b <your board> -d build <your app> -- \
    -DEXTRA_ZEPHYR_MODULES=$PWD/extdict \
    -DEXTRA_CONF_FILE=provision.conf
```

The load-bearing lines, and why each one is there:

```conf
CONFIG_SHELL=y
CONFIG_SHELL_LOG_BACKEND=n        # MUST be n - see "The trap" below
CONFIG_FLASH_SHELL=y              # flash erase / load / read / page_info
CONFIG_FLASH_PAGE_LAYOUT=y        # FLASH_SHELL depends on it

CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN=y
CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE=4096   # slack, not a cure
CONFIG_SHELL_BACKEND_SERIAL_TX_RING_BUFFER_SIZE=64
CONFIG_SHELL_BYPASS_READ_BUF_SIZE=128
CONFIG_SHELL_STACK_SIZE=4096
CONFIG_DEVICE_DT_METADATA=y       # lets you name the device by node label
```

The RX ring guards against the *host* outrunning the shell. The default is 64
bytes - about 5.5 ms of line time at 115200 - and the shell thread stops
draining the ring both inside `flash_write()` (a NOR page program is
milliseconds) and inside `z_shell_write()` while it emits its own
`Written chunk N` lines. 4096 bytes buys ~355 ms of slack for 4 KiB of SRAM in
a build that exists only to be provisioned.

It is not, however, the number that decides whether the transfer works.
`extdict_load.py` paces on the target's own acknowledgements, so at most one
256-byte buffer is ever in flight and the ring is never the limit; and raising
it from 4096 to 16384 was measured to stall at the identical byte offset. The
constraint that actually binds is the next section.

Add `CONFIG_REBOOT=y` if you want `kernel reboot cold` on the shell; the
extdict state is latched until reset either way (see the failure table).

### The trap: `SHELL_LOG_BACKEND` turns the strip off

```
config SHELL_LOG_BACKEND
	bool "Shell log backend"
	depends on LOG && !LOG_MODE_MINIMAL
	select MPSC_PBUF
	select LOG_OUTPUT
	default y if LOG
```
(`subsys/shell/Kconfig:288-293`)

and

```
config LOG_FMT_SECTION_STRIP
	...
	depends on !LOG_OUTPUT
```
(`subsys/logging/Kconfig.misc:60-66`)

So enabling `CONFIG_SHELL=y` in a build that has `CONFIG_LOG=y` pulls in
`LOG_OUTPUT` **by default**, which silently drops `LOG_FMT_SECTION_STRIP`. The
firmware still boots, still logs, still reads the dictionary - it just also
carries every format string in internal flash, which was the entire point of
the exercise. Same trap as `CONFIG_LOG_BACKEND_UART`, different door.

Four things now catch it, in the order you meet them:

1. **A configure-time warning.** The module's `CMakeLists.txt` checks
   `CONFIG_LOG_FMT_SECTION_STRIP` and, when it is off, prints a banner naming
   the cause - it walks the build's variables for anything matching
   `CONFIG_LOG_BACKEND_*_OUTPUT_TEXT` plus the known non-backend selectors
   (`SHELL_LOG_BACKEND`, `LOG_BACKEND_WS`, `LOG_MIPI_SYST_ENABLE`, ...) and
   lists whichever ones are set. It warns rather than fails, because a target
   without `LINKER_DEVNULL_SUPPORT` legitimately ends up in the same state.
2. **The generator's post-build line**, which tells strip-off apart from
   everything else at a glance:

   ```
   extdictgen: log_strings: 15360 B payload, 15616 B image, 1 region(s), ...
                         ^^^ strip on

   extdictgen: <none>: 0 B payload, 64 B image, 0 region(s), ...
                         ^^^ strip off - the linker kept the strings in rodata
   ```

3. **`extdict_load.py` refuses to provision an empty image** (no regions)
   unless you pass `--allow-empty`, and warns when the build directory's
   `.config` has `CONFIG_SHELL_LOG_BACKEND=y` or lacks
   `CONFIG_LOG_FMT_SECTION_STRIP=y`.
4. **The `.config` itself**, if you want to check by hand:

   ```sh
   grep -E 'LOG_FMT_SECTION_STRIP|LOG_OUTPUT|SHELL_LOG_BACKEND' build/zephyr/.config
   # want: CONFIG_LOG_FMT_SECTION_STRIP=y
   #       # CONFIG_LOG_OUTPUT is not set
   #       # CONFIG_SHELL_LOG_BACKEND is not set
   ```

A consequence of `SHELL_LOG_BACKEND=n` worth knowing: log messages never appear
*in the shell*. `LOG_EXTDICT_BACKEND` writes straight to the `zephyr,log-uart`
(or `zephyr,console`) node, so on a single-UART board log lines and shell
output interleave on the same wire. That is cosmetic for provisioning; if it
bothers you, point `zephyr,log-uart` at a second UART.

### Driving it from the host

```sh
west flash -d build                                  # firmware, as usual
python3 extdict/scripts/extdict_load.py \
    build/zephyr/log_dict.bin --port /dev/ttyACM1
```

That is the whole invocation. The flash device name and the partition offset
are read out of `build/zephyr/zephyr.dts` (the image's own build directory by
default, `--build-dir` to point elsewhere), the image is padded to `--align`
(default 4), and the script drives the same shell commands you would type. It
also reads the build's `.config` and warns about the settings that make
provisioning pointless. Useful overrides:

| flag | when |
|---|---|
| `--device NAME` / `--offset OFF` | no `zephyr.dts` at hand, or a different partition |
| `--align N` | write-block size larger than 4 |
| `--chunk N` / `--chunk-delay S` | pacing. The default is one 256-byte flash-load buffer per chunk, clocked by the target's `Written chunk` acknowledgements rather than by a delay. `--chunk 128 --chunk-delay 0.05` is the throttle that survives an active application |
| `--erase-size BYTES` / `--no-erase` | the partition is already erased, or you want a specific range gone |
| `--verify-full` | read the whole image back over `flash read` and compare, instead of only the 64-byte header |
| `-v` | print every command and reply - the first thing to try when it hangs |

Then reset the board (`kernel reboot cold`, or the button): the dictionary state
is latched until reset.

### The same thing by hand

Nothing the script does is privileged, and typing it is the fastest way to
debug a board that is not cooperating:

```
uart:~$ flash partitions
partition@0                      log_dict        0x00000000 64 KiB

uart:~$ flash page_info mx25r64 0
Page for address 0x0:
start offset: 0x0
size: 4096
index: 0

uart:~$ flash erase mx25r64 0x0 0x10000
Erase success.

uart:~$ flash load mx25r64 0x0 15616
Send 15616 bytes to complete flash load command
Loading...
```

...at which point the host sends 15616 raw bytes - no framing, no escaping - and
the device answers `Written chunk 0` ... `Written chunk 60`, `Read all`. (15616
is the *provisioning* build of the blinky sample; the same application without
`provision.conf` is 14720, because the shell subsystem brings log strings of its
own. The dictionary always belongs to the image that produced it.) Finish with:

```
uart:~$ flash read mx25r64 0x0 16
00000000: 5a 58 44 31 01 00 40 00  02 00 00 00 ... |ZXD1..@. ........|

uart:~$ kernel reboot cold
```

`flash load` refuses a size that is not a multiple of the device's write block
(4 bytes for `nordic,qspi-nor`, 1 byte for a generic `jedec,spi-nor`).
`extdictgen.py --pad-to 4` - the default - has already rounded the image up with
`0xff`, so `$(stat -c %s log_dict.bin)` is directly acceptable; on a device with
a larger write block rebuild with `--pad-to <write-block-size>` or let
`extdict_load.py --align` do it.

Argument parsing gotchas, all from `parse_helper()` (`flash_shell.c:53-91`) and
the command handlers:

* **The address is parsed base 16, the size base 0.** `flash load mx25r64 1000
  1000` writes 0x1000 = 4096 bytes at offset 0x1000 = 4096. Write sizes as
  decimal or with an explicit `0x`.
* **The device argument is optional for `load` and `read`, and defaults to the
  `zephyr,flash-controller` chosen node** - the *internal* flash on nearly every
  board. `flash load 0x0 15616` will happily overwrite your vector table. Always
  name the device.
* `flash erase` refuses a numeric first argument on purpose ("For safety,
  require explicit device name for erase operations") and defaults the size to
  one page if omitted.
* The device name is the devicetree node's full name (`mx25r6435f@0`); the node
  *label* (`mx25r64`) also works because `shell_device_get_binding()` falls back
  to `device_get_by_dt_nodelabel()` when `CONFIG_DEVICE_DT_METADATA` is on -
  which `CONFIG_SHELL` implies (`subsys/shell/Kconfig:37`) and `provision.conf`
  sets explicitly. `flash page_info` and tab-completion will tell you which
  names exist.
* The address is a **device offset, not a system address**: `0x0` for a
  partition at the start of the chip, never `0x10000000`.
* `flash erase` needs `CONFIG_FLASH_HAS_EXPLICIT_ERASE`; both NOR drivers select
  it, so this is only a concern on erase-less technologies.

### How long it takes

15 616 bytes at 115200 8N1 is 156 160 bits on the wire, about **1.4 s**. Add the
61 `Written chunk` replies, the erase (hundreds of milliseconds to seconds,
depending on the part and how much you erase) and host pacing, and the whole
operation is single-digit seconds - measured on an nRF5340 DK, 14 804 bytes
against an idle application takes **2 s** end to end, acknowledgement-paced. A 100 KB dictionary is ~9 s of wire time; if that matters, raise the
baud rate - bypass mode is raw bytes, nothing in it is baud-sensitive - or move
to route C.

**No debugger is involved at any point.** A production unit with a console
header and no SWD access can be provisioned in the field, and the same path
works over any shell transport (USB CDC-ACM, RTT, telnet) as long as it can
carry 8-bit data.

### If the shipping image must not carry a shell

`provision.conf` changes the image, so the `log_dict.bin` from a provisioning
build is the dictionary *for that provisioning build* - the shell brings its own
log strings, and its `build_id` differs. Two flows:

* **Simple:** ship the provisioning build. Build with the overlay, flash it,
  load its own dictionary, done. The shell costs flash and is an attack surface;
  for a debug or internal build that is usually an acceptable trade.
* **Production:** build both. Flash the *provisioning* image, use it to load the
  *production* build's `log_dict.bin`, then `west flash` the production image.
  That last step only rewrites internal flash, so the dictionary you just loaded
  survives and its `build_id` matches the image now running. Pass
  `--device`/`--offset` explicitly, or `--build-dir` pointing at the production
  build, so the script does not take its geometry from the wrong tree.

### The application must be quiescent (measured)

A `flash load` bypass transfer only completes reliably while the application is
idle. This was established on an nRF5340 DK, not inferred:

| Condition | Result |
|---|---|
| application idle, default settings | 14 804 B in **2 s**, `Read all` |
| application running its loop, default settings | stalls after ~1.8-2.5 kB |
| application running, `--chunk 128 --chunk-delay 0.05` | succeeds in **9 s** (~2.5 kB/s) |

Things that do **not** fix it, tested: raising
`CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE` from 4096 to 16384 (identical
stall point), shrinking the chunk to 128 B at the default delay, and halting the
log backend with `log backend <name> halt` (the console goes silent, the stall
remains). The interference is the running application starving the shell thread,
not console traffic and not RX buffering.

`extdict_load.py` measures console activity before it starts and warns when the
application is running, then paces itself on the target's `Written chunk`
acknowledgements so a stall is reported within a few hundred bytes rather than
after pushing the whole image.

**In practice:** provision right after a reset from a bring-up build that does not
start the application loop, or accept the throttled ~2.5 kB/s path.

### Failure modes

| Precondition missing | What you see |
|---|---|
| Application is running during the load | **The common one, and measured.** The transfer stalls part-way; `extdict_load.py` reports it within a few hundred bytes because it paces on the target's acknowledgements. Provision while the application is idle, or throttle with `--chunk 128 --chunk-delay 0.05`. Raising the RX ring does *not* help - see the section above |
| Host outruns the shell | **Silent data loss.** On a full RX ring the backend reads the byte into a dummy and throws it away - `/* No space in the ring buffer - consume byte. */` (`shell_uart.c:144-148`) - and its `RX ring buffer full.` warning goes to a log backend you just disabled. Bypass mode has no framing and no retransmit, so the byte count never completes and the shell sits in bypass forever. `extdict_load.py` avoids this by keeping at most one 256-byte buffer in flight; a hand-rolled loader must throttle itself |
| Size not a multiple of the write block | `Size must be %zu bytes aligned`, command returns `-EIO`, bypass never engages |
| Partition not erased first | Every chunk reports written; the bytes are the AND of old and new content, the CRC check fails at boot and the console says `extdict: dictionary missing` |
| Too few bytes sent | The shell stays in bypass mode - no prompt, no commands. Send the remaining bytes or reset the board. A second `flash load` gets `flash load supports setting bypass on a single instance.` |
| Too many bytes sent | The surplus is dropped (`bypass_cb` clamps with `left_to_read`), then bypass ends and the *next* bytes are parsed as shell commands |
| No reset after loading | Nothing changes on the console. `log_extdict_init()` latches: "NO_DICT/READY/MISMATCH are final" (`log_extdict_core.c:468-476`). A device that already decided the dictionary was missing keeps that verdict until reset |
| `CONFIG_SHELL_LOG_BACKEND` left at its default | Everything appears to work; internal flash still holds all the strings. See the trap above |
| Wrong UART | On a multi-VCOM board the shell and the console may not be the port you expect - on the nRF5340 DK it is **VCOM1 (`/dev/ttyACM1`)**, VCOM0 belongs to the network core. `extdict_load.py -v` shows exactly what came back |
| Log output interleaved with the transfer | Harmless in one direction: the extdict backend writes with `uart_poll_out()` on the same UART, so its lines land between shell replies. Let a noisy boot sequence finish before loading |

---

## Route C - program the SPI NOR directly

### When it applies

Volume production, or any time the board is already in a fixture: the cheapest
path is to write the NOR before or independently of the MCU. Also the answer
when the part is soldered on a socket, or when you buy pre-programmed parts.

Because the image is position-independent within its partition, this route is
purely "write these bytes at this offset of this chip". Everything the fixture
needs is in `log_dict.json`, so the production tooling never has to know
anything about Zephyr:

```json
"placement": {
  "partition_label": "log_dict_partition",
  "partition_offset": "0x0",
  "partition_size": "0x10000",
  "write_alignment": 4,
  "absolute_address": "0x10000000"
},
"image": { "size": 14720, "sha256": "a91be0...", "magic": "ZXD1" },
"identity": { "build_id": "0x896ea87f89bd7856", "build_string": "v4.4.0-..." }
```

Build the chip image from those two fields and write it:

```sh
python3 - <<'EOF'
import json
m = json.load(open('build/zephyr/log_dict.json'))
off = int(m['placement']['partition_offset'], 0)
img = open('build/zephyr/log_dict.bin', 'rb').read()
blob = bytearray(b'\xff' * 0x800000)          # 8 MiB part
blob[off:off + len(img)] = img
open('nor_image.bin', 'wb').write(bytes(blob))
EOF

flashrom -p <programmer> -w nor_image.bin          # in-circuit clip or socket
dpcmd --auto nor_image.bin -x ff                   # Dediprog
```

`dpcmd` is the same tool Zephyr's `dediprog` runner drives - "Dediprog (dpcmd)
flash only runner for SPI chips", `runners/dediprog.py:6` - though that runner
writes a whole application SPI image and is not a way to place a secondary
partition, so call the tool directly. Telink's `spi_burn` runner
(`--addr <start flash address to write>`, `spi_burn.py:37-38`) is the same
shape for that vendor's tooling.

`image.sha256` covers the padded image exactly as it should appear on the chip,
so a fixture can verify a readback without parsing the format at all.

### What the board must provide

Test points or a socket for the NOR's SCK/CS/IO0/IO1 (+IO2/IO3), and a way to
hold the MCU off the bus while the programmer drives it - a reset strap, or
power sequencing that keeps the MCU in reset. In-circuit programming of a shared
SPI bus with a running MCU does not work.

### Trade-offs and failure modes

* Fastest per unit and parallelisable, but it is **build-specific data on a
  chip programmed before the firmware**. Any firmware respin invalidates every
  pre-programmed part. Keep the dictionary partition's contents and the golden
  firmware image versioned together, and let the build-id mismatch banner be
  your safety net rather than your process.
* Writing the image at the wrong offset produces `extdict: dictionary missing` -
  no magic at area offset 0.
* An image from a different build produces
  `extdict: dictionary build mismatch, ...` and, with
  `CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH=y`, placeholders instead of
  possibly-wrong text.

---

## Route D - the application provisions itself at runtime

### When it applies

The device already has a transport - BLE, Wi-Fi, USB, mcumgr/SMP, a proprietary
serial protocol - and you want the dictionary to follow a firmware update
without a second tool. Also the only route when the dictionary lives somewhere
that is not a Zephyr flash device.

### Writing it into the partition

Receive the image over whatever you have and hand it to the flash map. Erase,
write in `flash_area_align()`-sized pieces, reboot:

```c
#include <zephyr/storage/flash_map.h>
#include <zephyr/sys/reboot.h>

/* Called once with the whole image; stream it in chunks of a multiple of
 * flash_area_align(fa) if it does not fit in RAM.
 */
static int dict_provision(const uint8_t *img, size_t len)
{
	const struct flash_area *fa;
	int rc;

	rc = flash_area_open(PARTITION_ID(log_dict_partition), &fa);
	if (rc != 0) {
		return rc;
	}

	if (len > fa->fa_size || (len % flash_area_align(fa)) != 0U) {
		rc = -EINVAL;		/* pad with 0xff to the write block */
	} else {
		rc = flash_area_erase(fa, 0, fa->fa_size);
		if (rc == 0) {
			rc = flash_area_write(fa, 0, img, len);
		}
	}

	flash_area_close(fa);

	if (rc == 0) {
		sys_reboot(SYS_REBOOT_COLD);	/* the state is latched */
	}

	return rc;
}
```

The reboot is not optional. `log_extdict_init()` returns the cached verdict once
the state is `READY`, `NO_DICT` or `MISMATCH`; a device that has already
rendered one placeholder line will not notice the new image
(`log_extdict_core.c:468-476`). The only way to provision without a reboot is to
do it before the first log message is processed.

### Exotic storage: `log_extdict_set_io()`

If the dictionary is not on a flash-map device - an EEPROM, a file on a mounted
filesystem, a RAM copy pulled down at boot, a host-provided blob - set
`CONFIG_LOG_EXTDICT_IO_CUSTOM=y` and register a reader:

```c
#include <zephyr_extdict/log_extdict.h>

static int dict_read(void *ctx, uint32_t off, void *dst, size_t len)
{
	return eeprom_read((const struct device *)ctx, off, dst, len);
}

static const struct log_extdict_io dict_io = {
	.read = dict_read,
	.size = DICT_IMAGE_SIZE,	/* bounds every device-side check */
	.ctx  = (void *)DEVICE_DT_GET(DT_NODELABEL(eeprom0)),
};

/* Before the first log message is processed - a SYS_INIT at APPLICATION
 * priority, or the top of main() with LOG_PROCESS_THREAD_STARTUP_DELAY_MS set.
 */
(void)log_extdict_set_io(&dict_io);
```

Until a reader is registered, lookups report `IO_ERROR` and the backend renders
placeholders; `IO_ERROR` is the one state that is *not* latched, so registering
late still recovers. `log_extdict_set_io()` returns `-EALREADY` if the core has
already settled on a dictionary.

### mcumgr / SMP, honestly

* **`img_mgmt` upload will not carry this image.** The first chunk is checked
  against the MCUboot header magic and rejected otherwise -
  `if (hdr->ih_magic != IMAGE_MAGIC)` (`grp/img_mgmt/src/zephyr_img_mgmt.c:711`).
  Our image starts with `ZXD1`. `MCUMGR_GRP_IMG_DIRECT_UPLOAD` widens *which*
  slot you may target, not what may be in it.
* **`fs_mgmt` upload works, but only into a filesystem** - `MCUMGR_GRP_FS`
  `depends on FILE_SYSTEM` (`grp/fs_mgmt/Kconfig:15-17`). That is a real route if
  your product already mounts LittleFS on the external NOR: upload
  `log_dict.bin` as a file, then either copy it into the raw partition with the
  code above, or skip the partition entirely and back
  `log_extdict_set_io()` with `fs_read()`/`fs_seek()`. Note the fs_mgmt Kconfig's
  own warning that it exposes the whole filesystem to any SMP client.
* **`MCUMGR_TRANSPORT_SHELL`** puts SMP on the shell UART, which coexists with
  route B (`SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE` already defaults to 256
  when it is enabled).

### Failure modes

| Precondition missing | What you see |
|---|---|
| No reboot after writing | Console keeps the pre-write verdict; placeholders continue |
| Write length not a multiple of `flash_area_align()` | `flash_area_write()` returns `-EINVAL` (or the driver asserts) |
| Partition not erased | Written bytes are ANDed with the old content; boot reports `dictionary missing` (CRC) |
| Custom IO `size` too small | Regions fail the bounds check in `extdict_load()`; state `NO_DICT` |
| Reader registered after the first log message settled the state | `-EALREADY`, placeholders until reboot |

---

## E - Custom board checklist

1. **Partition in devicetree.** A classic `fixed-partitions` child labelled
   `log_dict_partition`, on the flash device that holds the dictionary:

   ```dts
   &my_nor {
   	partitions {
   		compatible = "fixed-partitions";
   		#address-cells = <1>;
   		#size-cells = <1>;

   		log_dict_partition: partition@0 {
   			label = "log_dict";
   			reg = <0x00000000 0x00010000>;
   		};
   	};
   };
   ```

   Not `zephyr,mapped-partition` if you want route A's hex placement.
2. **Size >= image.** The build already enforces this: `CMakeLists.txt` passes
   the partition size as `--max-size`, and the generator fails with `image is N
   bytes but the dictionary partition holds M; grow the log_dict_partition`.
   Leave headroom - the section grows with every new log call site.
3. **`CONFIG_LOG_EXTDICT_XIP_BASE`** only if you are taking route A. It is the
   address at which the *programmer* sees offset 0 of that flash device. If you
   are not producing a hex, set `CONFIG_LOG_EXTDICT_GEN_HEX=n` and ignore it -
   `log_dict.bin` is all routes B, C and D need.
4. **Pick the route** from the table at the top. If in doubt, B: copy
   `samples/extdict_blinky/provision.conf` into your application, ship
   `scripts/extdict_load.py` with your factory tooling, and nothing about your
   board has to be known to west. Decide at the same time whether the shipping
   image carries the shell (see "If the shipping image must not carry a shell").
5. **Confirm it on hardware.** Three independent checks:

   * The banner, printed once by the backend the first time the dictionary
     settles (`log_backend_extdict.c:607-618`):

     ```
     extdict: dictionary ready, build 'v4.4.0-12086-g86dd2f3b0295' id 0x1c3f...e0, expected 0x1c3f...e0
     ```

     `missing` means no valid `ZXD1` at area offset 0 (or a failed CRC),
     `build mismatch` means a dictionary from another build, `i/o error` means
     the storage never opened - on a `FLASH_MAP` build that usually means the
     flash-map reader was not eligible and the choice fell back to
     `LOG_EXTDICT_IO_CUSTOM`.
   * The magic, straight off the device:

     ```
     uart:~$ flash read mx25r64 0x0 16
     00000000: 5a 58 44 31 01 00 40 00  02 00 00 00 ... |ZXD1..@. ........|
     ```

     `ZXD1`, version 1, `header_len` 64, flags `0x2` (payload CRC valid). This is
     what `extdict_load.py` checks by default after a load; `--verify-full`
     compares the whole image byte for byte over `flash read`.
   * Real log lines with real text. That is the actual acceptance test: if the
     dictionary were wrong, the bodies would be `<extdict: ...>` placeholders
     and the source name a `?`.

   Off-target, `extdictgen.py --dump log_dict.bin` parses and CRC-checks an
   image, and `extdictgen.py <zephyr.elf> --verify-image log_dict.bin
   --build-header build/zephyr/include/generated/zephyr/version.h` checks a
   readback against the ELF it should have come from - region geometry, payload
   bytes and build identity, with trailing padding reported and not faulted.

## See also

* `doc/tooling.md` - integrating the image into a programmer you already own:
  the manifest schema, the three address spaces, parsing the image without a
  library. Read it before writing factory tooling for route C.
* `doc/format.md` - the image layout, the padding rules, the identity binding.
* `doc/design.md` - why there is no index, and what the limitations are.
* `samples/extdict_blinky/README.md` - the nRF5340 DK walkthrough, with both the
  merged-hex route and the shell route side by side.
* `samples/extdict_blinky/provision.conf` - the provisioning overlay, with the
  reasoning for every symbol in it.
* `scripts/extdict_load.py --help`, `scripts/extdictgen.py --help`.
* `drivers/flash/flash_shell.c` in Zephyr - `cmd_load`, `bypass_cb`, `cmd_erase`,
  `parse_helper` are 250 lines and worth reading before you automate against
  them.
