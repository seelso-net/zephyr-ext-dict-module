# extdict host tools

Two scripts, one per half of the problem. `extdictgen.py` **makes** the
dictionary image; `extdict_load.py` **puts it on the device**.

| script             | when it runs                          | needs                     |
|--------------------|---------------------------------------|---------------------------|
| `extdictgen.py`    | automatically, after every build      | `pyelftools`, `intelhex`  |
| `extdict_load.py`  | by hand, when the dictionary changes  | `pyserial`                |

Both are plain `python3`, take `--help`, and exit non-zero on failure.

---

## extdictgen.py - build the image

`CONFIG_LOG_EXTDICT_GEN=y` (the default) runs this as a post-build step, so a
normal `west build` already leaves the outputs in `build/zephyr/`:

| file                 | what it is                                                 |
|----------------------|------------------------------------------------------------|
| `log_dict.bin`       | the dictionary image, `doc/format.md` v1                    |
| `log_dict.json`      | manifest: where the image goes, and what it is              |
| `log_dict.hex`       | the image at an absolute address (memory-mapped flash only) |
| `extdict_merged.hex` | `zephyr.hex` + `log_dict.hex` in one file                   |

The generator copies the byte-exact contents of the ELF's `log_strings`
section - the section `CONFIG_LOG_FMT_SECTION_STRIP` keeps *out* of the
firmware - into a self-describing image. No index is emitted: Zephyr
identifies each string by its link-time address, so `address - region.base`
is already the offset into the payload.

### Running it by hand

```sh
scripts/extdictgen.py build/zephyr/zephyr.elf \
    --out-bin build/zephyr/log_dict.bin \
    --build-header build/zephyr/include/generated/zephyr/version.h \
    --max-size 0x10000
```

`--build-header` is what binds the image to the firmware: the `build_id` is
FNV-1a-64 over `BUILD_VERSION`, and the device compares it against its own at
boot. Without it the image gets `build_id 0` and the device cannot tell a
stale dictionary from a fresh one.

### Inspecting an image

```sh
scripts/extdictgen.py --dump build/zephyr/log_dict.bin
```

prints the header, the region table and a verdict; exit status 0 means a
device would accept it.

```sh
scripts/extdictgen.py build/zephyr/zephyr.elf \
    --verify-image build/zephyr/log_dict.bin \
    --build-header build/zephyr/include/generated/zephyr/version.h
```

goes further and checks the image against the ELF it claims to describe -
geometry, payload bytes and build identity. This is the one to run when a
board is printing placeholders and you want to know whether the image or the
provisioning is at fault.

### Options worth knowing

| option                | why                                                          |
|-----------------------|--------------------------------------------------------------|
| `--pad-to N`          | pad with `0xff` to a multiple of N (default 4). `flash load` rejects a size that is not a multiple of the write-block size; padding is free, because readers size everything from `payload_len` and the region `len`. |
| `--max-size BYTES`    | fail when the image outgrows the partition, at build time rather than on the bench. |
| `--section NAME`      | embed another section too (repeatable, up to 8 regions).      |
| `--allow-empty`       | emit a valid empty image when the section is missing - what the build uses on targets with no `LINKER_DEVNULL_SUPPORT`. |
| `--out-manifest PATH` | the JSON `extdict_load.py` and third-party programmers read.  |

---

## Provisioning over the shell

`extdict_load.py` writes `log_dict.bin` into the dictionary partition through
Zephyr's flash shell. It needs a serial port and a flash driver - **no
debugger, no memory-mapped flash, no vendor tooling** - so it works on a
custom board, on a non-Nordic SoC, and on a SPI NOR that is not memory-mapped
at all.

That matters because `extdict_merged.hex` does not travel: programming
external flash from a hex file needs runner support that, across all of
`zephyr/scripts/west_commands/runners/`, only the Nordic runners and
`amebaflash` have. On the nRF5340 DK it works because the QSPI NOR is
memory-mapped at `0x10000000` *and* `nrfutil` is passed
`--ext-mem-config-file`. Neither is true in general.

### What the target needs

```conf
CONFIG_SHELL=y
CONFIG_FLASH_SHELL=y          # depends on FLASH_PAGE_LAYOUT
CONFIG_SHELL_LOG_BACKEND=n    # NOT optional - see below
```

`CONFIG_SHELL_LOG_BACKEND` is `default y if LOG` and it `select LOG_OUTPUT`,
while `CONFIG_LOG_FMT_SECTION_STRIP` `depends on !LOG_OUTPUT`. **Turning on
the shell turns off the string strip** - silently, with a perfectly valid
`log_dict.bin` still landing in `build/zephyr/`. You would be provisioning a
dictionary for an image that still contains every one of its format strings.

Three things catch that: extdict's `CMakeLists.txt` prints a configure-time
`WARNING`, `extdict_load.py` refuses an image with no regions, and
`extdict_load.py` warns when it finds `CONFIG_SHELL_LOG_BACKEND=y` in the
build directory's `.config`.

`samples/extdict_blinky/provision.conf` is a ready-made overlay with that line
and the serial-backend sizing, each setting explained.

### Typical run

```sh
west build -p always -b <board> -d build <app> -- -DEXTRA_CONF_FILE=provision.conf
west flash -d build
scripts/extdict_load.py build/zephyr/log_dict.bin --port /dev/ttyACM1
```

Then reset the board. That is the whole flow; everything else is defaults.

On the nRF5340 DK the shell is on **VCOM1 (`/dev/ttyACM1`)**, not `ttyACM0`.

```
extdict_load: build/zephyr/log_dict.bin: 15616 B, 1 region(s), build_id 0x… 'v4.4.0-…'
extdict_load: target 'mx25r6435f@0' offset 0x0 on /dev/ttyACM1 @ 115200, 1024 B chunks
extdict_load: erasing 16384 bytes at 0x0 on 'mx25r6435f@0'
extdict_load: sending 15616/15616 B (100%)
extdict_load: target wrote 61 chunks: Read all
extdict_load: wrote 15616 bytes to 'mx25r6435f@0' at 0x0, verified 64 B. Reset the target …
```

### What it does, in order

1. **Reads the image** and checks the `ZXD1` magic and header. An image with
   no regions is refused (`--allow-empty` overrides).
2. **Works out where the bytes go.** `log_dict.json` first - it is written by
   the same CMake step that placed the partition - then `build/zephyr/`'s
   `zephyr.dts`, which additionally resolves the `soc-nv-flash` hop (a
   partition under an internal-flash node belongs to the flash *controller*
   device) and collects the node labels as fallback names. Ambiguity is never
   guessed at: it fails and tells you to pass `--device`/`--offset`.
3. **Pads** the image to `--align` (default 4) with `0xff`. If the target then
   answers `Size must be N bytes aligned`, its real write-block size is
   adopted and the load is retried.
4. **Erases**, unless `--no-erase`. The range is grown to whole erase pages
   using `flash page_info`, because `cmd_erase()` passes the offset and size
   straight to `flash_erase()` and drivers reject anything not aligned to
   their erase unit. Erasing into the neighbouring partition is refused.
5. **Loads**: `flash load <dev> <off> <size>`, waits for
   `Send N bytes to complete flash load command` and `Loading...`, then
   streams the raw bytes with a progress line on stderr.
6. **Verifies**: `flash read <dev> <off> 64` and compares the 64 header bytes,
   magic first. `--verify-full` reads the whole image back instead.

### On the wire

Nothing you could not type by hand:

```
uart:~$ flash erase mx25r6435f@0 0x0 16384
Erase success.
uart:~$ flash load mx25r6435f@0 0x0 15616
Send 15616 bytes to complete flash load command
Loading...
<<< 15616 raw bytes, no framing, no escaping >>>
Written chunk 0
…
Read all
uart:~$ flash read mx25r6435f@0 0x0 64
00000000: 5a 58 44 31 01 00 40 00  02 00 00 00 …  |ZXD1..@. ……|
```

Addresses are parsed as hex (`parse_helper()` uses base 16), sizes with base
0. The address is an **offset within the flash device**, not a system address:
on the DK the partition is at `0x0`, not `0x10000000`.

### Flow control, and why it is the interesting part

`flash load` puts the shell into bypass mode: every following byte goes
straight into a 256-byte buffer and gets `flash_write()`n when it fills. There
is no acknowledgement, no framing and no retransmit, so a single dropped byte
corrupts the dictionary and hangs the transfer - the shell waits forever for a
byte count that can no longer arrive.

Two independent things drop bytes.

**The host outrunning the shell.** The shell thread stops draining its RX ring
while it is inside `flash_write()`; `uart_rx_handle()` then reads the byte into
a dummy and throws it away, and with `CONFIG_SHELL_LOG_BACKEND=n` - which the
strip requires - even the `"RX ring buffer full."` warning is invisible. The
loader removes this failure mode by *self-clocking*: `bypass_cb()` prints
`Written chunk N` after every 256-byte buffer it commits, so the loader sends
one 256-byte chunk, waits for that counter to advance, and only then sends the
next. At most one buffer is ever in flight, on any flash, at any speed - no
magic delay to tune.

**The application starving the shell thread.** This is the one that actually
bites, and it is measured, not theorised: on an nRF5340 DK the same image loads
in 2 s against an idle application and stalls after ~2 kB when the application
loop is running. Raising the RX ring from 4096 to 16384 stalls at the identical
offset, so it is not a buffering problem. The loader warns when it sees console
traffic before it starts, and reports a stall within a few hundred bytes.

Remedies, in order: provision while the application is idle (reset and go, or
use a bring-up build that does not start it); failing that, throttle hard with
`--chunk 128 --chunk-delay 0.05` (~2.5 kB/s, verified to survive an active
application).

### Options

| option | meaning |
|---|---|
| `--port DEV` | serial port (required) |
| `--baud RATE` | default 115200 |
| `--device NAME` | flash device name the shell knows, e.g. `mx25r6435f@0`; both the DT node name and (with `CONFIG_DEVICE_DT_METADATA=y`) the node label work |
| `--offset OFF` | partition offset within that device |
| `--build-dir DIR` | where to find `log_dict.json` / `zephyr.dts` / `.config` (default: the image's parent directory) |
| `--align N` | pad to a multiple of N bytes (default 4) |
| `--chunk N`, `--chunk-delay S` | streaming pace, see above |
| `--no-erase` | the partition is already erased |
| `--erase-size BYTES` | erase exactly this much instead of asking `flash page_info` |
| `--no-verify` / `--verify-full` | skip the header check / compare every byte |
| `--allow-empty` | write an image with no regions anyway |
| `--prompt STR` | non-default shell prompt (default `uart:~$`) |
| `--timeout S` | per-command timeout, default 10 s (erase gets more) |
| `-v` | print every command and reply |

### When it goes wrong

| symptom | what it means |
|---|---|
| `no 'uart:~$' prompt on …` | wrong port (VCOM1 on the DK), wrong baud, no `CONFIG_SHELL`, or another program holds the port |
| `the target does not know that command` | no `CONFIG_FLASH_SHELL=y` |
| `the target has no flash device called …` | run `device list` and `flash partitions` on the target and pass `--device`/`--offset` |
| `carries no regions: there is nothing to provision` | the strip was off in the build that produced this image - almost always `CONFIG_SHELL_LOG_BACKEND` |
| `never reported 'Read all'` | bytes were dropped. **Reset the board** (it is stuck in bypass mode), then retry with a smaller `--chunk` |
| `Erase Failed, code -22` | the offset or size is not a multiple of the erase unit |
| device still prints placeholders | the dictionary is from another build - check `build_id` with `extdictgen.py --dump`, and reflash both |

### Provisioning an image that ships without a shell

`provision.conf` changes the firmware, so its `log_dict.bin` is the dictionary
*for that provisioning build*. Two ways to end up consistent:

* **Simple:** build with the overlay, flash it, load its own dictionary, ship
  that. The shell stays in the product.
* **Shell-free product:** build both. Flash the provisioning image, load the
  *production* build's `log_dict.bin`, then `west flash` the production image.
  That last step only rewrites internal flash, so the dictionary survives and
  its `build_id` matches the firmware now running.
