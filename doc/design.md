# extdict architecture (as built)

## Problem

Zephyr's dictionary logging removes format strings from the firmware image but
makes the serial stream unreadable without host tooling and a per-build JSON
database. extdict keeps the removal - and moves the decoding onto the device:
the string database lives in a flash partition, and a log backend renders
standard text by fetching each string on demand. The console user cannot tell
the difference; internal flash no longer carries any log format string.

## Division of labor

| Piece | Where | Job |
|---|---|---|
| String elision | stock Zephyr (`LOG_FMT_SECTION` + `LOG_FMT_SECTION_STRIP`) | unchanged; extdict only selects it |
| `extdictgen.py` | host, post-build | copies the `log_strings` section bytes into a self-describing image; emits bin/hex/merged-hex |
| `log_extdict_core.c` | device | validates the image, resolves address -> string with one bounded flash read, LRU-caches |
| `log_backend_extdict.c` | device | deferred log backend; patches the package's format pointer, renders text identical to the stock backend |

## Key decisions

1. **No index.** Zephyr already identifies strings by link-time address and the
   section is contiguous, so `file_off + (addr - region.base)` IS the lookup.
   Zero RAM tables, reads bounded by the string length.
2. **The strip stays a linker concern.** extdict does not re-implement
   elision; it consumes the existing mechanism, so platform support is
   identical to upstream (Cortex-M, RV32 today) and degrades to direct memory
   reads elsewhere - same config, every platform.
3. **Own 300-line text formatter.** `LOG_FMT_SECTION_STRIP` depends on
   `!LOG_OUTPUT`, so `log_output.c` cannot be linked. The formatter is a
   faithful port (timestamp math, colors, source dot-join, hexdump layout),
   proven byte-identical on hardware.
4. **Identity = version-string hash + region geometry.** FNV-1a-64 of
   `BUILD_VERSION` catches different builds; the region base/len check against
   `_log_strings_list_start/_end` catches same-version relinks. Both proven on
   hardware (a stale dictionary with an identical version hash was detected by
   geometry alone).
5. **Fail into placeholders, never into faults.** Missing/corrupt/stale
   dictionary, oversized packages, truncated fetches (with a
   dangling-`%` sanitizer), panic mode without a panic-safe flash driver: every
   path renders a bounded placeholder plus package hex and keeps the stream
   alive.

## Numbers (nRF5340 DK, blinky with 26 log sites)

| | stock text backend | extdict |
|---|---|---|
| format strings in internal flash | 14 464 B | **0 B** |
| module + core code | - | 3 286 B |
| static RAM (default buffers) | - | 1 595 B |
| output parity | reference | 88/88 lines identical |

Break-even on this sample is negative (the QSPI driver + flash map cost
~4.7 KB the text build did not pay); with the flash stack already present -
any product doing FOTA or external storage - the win begins at roughly 7 KB of
log strings and grows linearly. Real applications carry tens to hundreds of
KB of format strings.

## Flow

```
LOG_INF("x %d", v)                                  post-build
  |  fmt string -> log_strings @0x00100000           extdictgen.py
  |  package: [desc][&fmt][v]                        zephyr.elf -> log_dict.bin
  v                                                     |
log core (deferred) -> log_backend_extdict              v
  |  fmt in dict range? --------- yes --> flash read @ file_off+(addr-base)
  |  (cache first; miss = 1-3 chunked reads)  |
  v                                           v
  patch package fmt ptr -> RAM buffer, cbpprintf() -> "[00:00:01.234] <inf> m: x 5"
```

## Limitations (v1)

- Deferred mode only (flash reads must not run in ISR context).
- A `%s` argument pointing INTO the stripped section faults (same class as
  upstream's `%p` caveat); ordinary literal arguments live in rodata and work.
- Panic mode serves cache-only unless `LOG_EXTDICT_PANIC_FETCH` declares the
  flash driver panic-safe.
- A settled NO_DICT/MISMATCH state persists until reboot (flash the dictionary
  before or with the app; `extdict_merged.hex` makes that one operation).
- Same-length string edits under an unchanged version string are undetectable
  (documented hole; geometry catches everything that moves an address).
- `zephyr,mapped-partition` nodes are not supported for hex placement; use a
  classic fixed-partitions entry.

## Upstreaming path

The module is deliberately shaped like `subsys/logging/backends/`: the core
could land as `log_backend_dict_storage` with the formatter replaced by
`log_output.c` once `LOG_FMT_SECTION_STRIP`'s `!LOG_OUTPUT` dependency is
relaxed upstream (that dependency encodes "text rendering needs in-image
strings", which this backend disproves). Until then it ships MIT as a module.
