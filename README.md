# extdict — external-flash dictionary logging for Zephyr

Zephyr's dictionary-based logging removes log format strings from the firmware
image, but ships the decoding work to the host: you capture a binary stream and
run a Python parser against a per-build JSON database.

**extdict keeps the strings off the internal flash *and* keeps the console
human-readable.** The string database lives in a flash partition on the device
(typically external QSPI/SPI NOR); a log backend fetches each format string on
the fly and renders the exact same text a standard Zephyr text backend would.
For whoever is looking at the serial port, nothing changes.

```
   internal flash                     external flash
  ┌────────────────┐                 ┌──────────────────┐
  │ code           │   addr-base     │ log_dict image   │
  │ (no fmt        │  ──────────►    │ = log_strings    │
  │  strings)      │   direct read   │   section bytes  │
  └────────────────┘                 └──────────────────┘
          │                                   │
          └── binary log msg ──► backend ─────┘
                                    │ fetch + cbpprintf
                                    ▼
                     [00:00:01.234,567] <inf> app: text …
```

## Why the dictionary needs no index

Zephyr identifies every log string by its link-time address. The dictionary
image stores the `log_strings` section **verbatim**, so
`address − region.base` *is* the byte offset of the string. Lookup is one
bounded flash read; RAM cost is a small LRU cache and two work buffers.

## Usage

1. Add the module. Either drop it into your application's `west.yml`:

   ```yaml
   manifest:
     remotes:
       - name: seelso
         url-base: https://github.com/seelso-net
     projects:
       - name: extdict
         remote: seelso
         repo-path: zephyr-ext-dict-module
         revision: main
         path: modules/extdict
   ```

   then `west update`. Or point at a local checkout for a one-off build:
   `-DEXTRA_ZEPHYR_MODULES=/path/to/extdict`.
2. Add a fixed partition labeled `log_dict_partition` on any flash-map device.
3. `CONFIG_LOG_EXTDICT=y` (and `CONFIG_LOG_BACKEND_UART=n` — a text backend
   would drag in `LOG_OUTPUT`, which disables the string strip).
4. Build. The post-build step emits `log_dict.bin` / `log_dict.hex` /
   `extdict_merged.hex`. Flash the merged hex and you are done.

See `samples/extdict_blinky` for a complete nRF5340 DK example.

## Documentation

| Document | For |
|---|---|
| [`doc/design.md`](doc/design.md) | how the module works and why |
| [`doc/flashing.md`](doc/flashing.md) | getting the image into flash — four routes, incl. custom boards |
| [`doc/tooling.md`](doc/tooling.md) | **integrating the artifacts into your own production tooling** |
| [`doc/format.md`](doc/format.md) | normative image-format spec |

Upstream Zephyr runners cannot program external flash on most targets, so
production programmers are usually custom. Every build emits `log_dict.json`, a
machine-readable descriptor of the image and where it belongs, so such a tool
never has to parse the devicetree or the `.config`.

## Portability

Works on every platform standard dictionary logging supports. On targets with
`LINKER_DEVNULL` support (Cortex-M, 32-bit RISC-V) the strings are stripped
from the image — that is where the flash savings come from. On other targets
the backend transparently falls back to reading the strings from memory, so
the same application configuration builds and behaves identically everywhere.

## License

**MIT OR Apache-2.0**, at your option — `LICENSE.MIT` and `LICENSE.Apache-2.0`.

One file is Apache-2.0 only: the text-formatting code in
`src/log_backend_extdict.c` (timestamp math, color codes, prefix field order,
hexdump layout) is derived from Zephyr's `subsys/logging/log_output.c`,
Copyright (c) 2018 Nordic Semiconductor ASA. It had to be ported rather than
linked because `LOG_FMT_SECTION_STRIP` depends on `!LOG_OUTPUT`. Since
Apache-2.0 is one of the two options for everything else, a consumer taking
the whole module under Apache-2.0 sees a single uniform license — and that is
also the path if this is ever contributed to Zephyr upstream.
