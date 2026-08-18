<!--
Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
SPDX-License-Identifier: MIT OR Apache-2.0
-->

# Integrating extdict into your own flashing tool

Upstream Zephyr runners cannot program external flash on most targets, so
production tooling is usually custom. This document is the technical background
an engineer needs to teach an existing programmer about the dictionary image —
what the build emits, what the bytes mean, where they go, and how to verify the
result. It assumes no willingness to use `extdictgen.py` at runtime and no
willingness to guess.

Companion documents: [`flashing.md`](flashing.md) picks a route and gives
commands; [`format.md`](format.md) is the normative image-format spec; this file
is the integration reference.

---

## The 60-second version

The build writes `log_dict.json` next to `log_dict.bin`. Everything a programmer
needs is in it:

```jsonc
{
  "image":     { "file": "log_dict.bin", "size": 14720, "sha256": "a91be0…" },
  "identity":  { "build_id": "0x896ea87f89bd7856", "payload_crc32": "0x177ff2dd" },
  "placement": { "partition_device": "mx25r6435f@0",
                 "partition_offset": "0x0",
                 "partition_size":   "0x10000",
                 "absolute_address": "0x10000000",
                 "write_alignment":  4 }
}
```

> **Erase `partition_size` bytes at `partition_offset`, write `log_dict.bin`
> there, read the first four bytes back and check they are `ZXD1`.**

That is the whole integration. The rest of this document explains why each field
exists and what goes wrong if you ignore it.

---

## 1. What the build emits

All paths are relative to `<build>/zephyr/`.

| File | Produced when | Contents | Use it for |
|---|---|---|---|
| `log_dict.bin` | always | the dictionary image, exactly as it must appear at the start of the partition | **the file your tool programs** |
| `log_dict.json` | always | machine-readable descriptor of the above | **driving your tool** |
| `log_dict.hex` | `LOG_EXTDICT_GEN_HEX` | the same bytes as Intel HEX at the absolute address | memory-mapped flash + a runner that groks it |
| `extdict_merged.hex` | `LOG_EXTDICT_GEN_MERGED_HEX` | application HEX with the dictionary HEX merged in | one-shot programming on supported boards |
| `zephyr.hex` / `zephyr.bin` | stock Zephyr | the application, **without** log format strings | your normal firmware artifact |
| `zephyr.elf` | stock Zephyr | application **with** the strings, in a non-loadable section | offline analysis, independent extraction (§7) |

### One name collision worth knowing about

Two similarly named JSON files land in the same directory:

| File | Owner | Purpose |
|---|---|---|
| `log_dict.json` | **extdict** | the manifest described here |
| `log_dictionary.json` | **Zephyr** | the stock host-side dictionary database |

`CONFIG_LOG_EXTDICT` selects `LOG_DICTIONARY_DB` (it is a promptless
prerequisite of the string strip), which makes Zephyr emit its own database as a
side effect. extdict does not use it, and your tool must not confuse the two.
It is harmless and occasionally useful: it lets you decode a captured *binary*
dictionary stream on a host with Zephyr's own parser.

---

## 2. Three address spaces — the thing to get right

This is where integrations go wrong. Three independent numbers are in play and
they are not interchangeable.

```
  LINK SPACE                    PARTITION SPACE              ABSOLUTE SPACE
  where strings live            offset in the flash          what a programmer
  logically, in the ELF         device                       addresses
  ┌───────────────────┐         ┌───────────────────┐        ┌──────────────────┐
  │ 0x00100000        │         │ 0x0               │        │ 0x10000000       │
  │ …0x00103880       │         │ size 0x10000      │        │ …0x1000397f      │
  └───────────────────┘         └───────────────────┘        └──────────────────┘
  stored INSIDE the image       where you write              XIP base + offset;
  (region[].link_base);         the bytes                    exists only if the
  the DEVICE uses these                                      flash is memory-mapped
  YOUR TOOL IGNORES THESE       ← your tool needs this       ← only for HEX output
```

The numbers above are real, from the nRF5340 DK sample build.

- **Link space** is an artefact of `CONFIG_LOG_FMT_SECTION_STRIP`: the linker
  puts `log_strings` in a non-loadable region adjacent to ROM (`0x00100000` here
  = ROM end). The image records these addresses in its region table so the
  device can turn a format-string pointer into a file offset. **A programmer
  never uses them.** Seeing `0x00100000` inside the image and concluding the
  image belongs at `0x00100000` is the classic mistake — that address is inside
  internal flash and writing there would corrupt the application.
- **Partition space** is what your tool needs: `placement.partition_offset` and
  `placement.partition_size`, taken from the `log_dict_partition` devicetree
  node.
- **Absolute space** exists only when the dictionary flash is memory-mapped
  (`CONFIG_LOG_EXTDICT_XIP_BASE` + partition offset). It is what `log_dict.hex`
  is placed at. On a board whose SPI NOR is not memory-mapped there is no
  meaningful absolute address, `LOG_EXTDICT_GEN_HEX` should stay off, and only
  `log_dict.bin` + the manifest are meaningful.

### The image must start at the partition base

The image is *relocatable with its partition* — move the partition and nothing
inside the image changes — but the image's byte 0 must land on the partition's
byte 0. The device computes every read as `file_off + (addr − base)` relative to
the flash area's start. Writing the image at a non-zero offset inside the
partition breaks every lookup and is not detected by the CRC (which covers only
region payloads, not placement).

---

## 3. The manifest schema

`log_dict.json`, `manifest_version: 1`. Consumers **must** check
`manifest_version` and **must** ignore unknown keys; the schema grows additively.

### `image`

| Field | Type | Meaning |
|---|---|---|
| `file` | string | basename of the image, in the same directory |
| `size` | int | bytes to program, padding included |
| `body_size` | int | bytes before padding |
| `pad_size` | int | trailing `0xff` bytes added for write alignment |
| `pad_byte` | string | always `"0xff"` — the erased state of NOR |
| `sha256` | string | over the whole `size` bytes; use it to detect a stale or truncated file |
| `magic` | string | `"ZXD1"` — the first four bytes of the image |
| `format_version` | int | image format version (see `format.md`) |
| `endianness` | string | `"little"` or `"big"` — the *target's* order, which the image is written in |

### `identity`

| Field | Type | Meaning |
|---|---|---|
| `build_id` | hex string | FNV-1a-64 of the build version string; `0x0` means "unknown" |
| `build_string` | string | the human-readable version, e.g. `v4.4.0-12086-g86dd2f3b0295` |
| `payload_crc32` | hex string | IEEE CRC-32 over region payloads in table order |

`build_id` is how a device decides the dictionary belongs to the firmware it is
running. **Archive the application artefact and the dictionary together, keyed
by this value.** A programmer that can flash them independently must refuse to
pair mismatched ones — the device will detect it and degrade to placeholders,
but that is a field failure you can prevent at the bench.

### `placement`

| Field | Type | Meaning |
|---|---|---|
| `partition_label` | string | always `"log_dict_partition"` |
| `partition_device` | string \| null | devicetree name of the flash device, e.g. `"mx25r6435f@0"` — the name Zephyr's shell and `device_get_binding()` use |
| `partition_offset` | hex string \| null | **offset within that device** |
| `partition_size` | hex string \| null | partition size; `image.size` must not exceed it |
| `absolute_address` | hex string \| null | XIP base + offset; `null` when no HEX is produced |
| `write_alignment` | int | the image is already padded to this multiple |

Any field can be `null` when the build could not determine it (for example a
`LOG_EXTDICT_IO_CUSTOM` build with no partition in the devicetree). A `null`
your tool needs is an error to surface, never a value to guess.

### `regions`

Informational: the link-space geometry (`section`, `link_base`, `length`) the
image describes. Useful for diagnostics and for cross-checking against the ELF;
not needed to program.

---

## 4. Reading the image without any library

If you would rather validate the image yourself than trust the manifest, the
header is 64 bytes and the region table is 16 bytes per entry. A complete
reader, in the spirit of what the device does:

```python
import struct, zlib

def parse(image):                       # image: bytes
    if image[:4] != b'ZXD1':
        raise ValueError('not an extdict image')
    (version, header_len, flags, build_id, crc32,
     payload_len, region_count) = struct.unpack_from('<HHIQIIB', image, 4)
    if version != 1:
        raise ValueError(f'unsupported format version {version}')

    endian = '>' if flags & 0x1 else '<'          # bit0: big-endian target
    build_str = image[32:56].split(b'\0')[0].decode()

    regions, payload = [], b''
    for i in range(region_count):
        off = header_len + i * 16
        base, length, file_off, _ = struct.unpack_from(endian + 'IIII', image, off)
        regions.append((base, length, file_off))
        payload += image[file_off:file_off + length]

    if flags & 0x2 and zlib.crc32(payload) != crc32:   # bit1: CRC valid
        raise ValueError('payload CRC mismatch')
    return build_id, build_str, regions
```

Note the header is parsed little-endian up front purely to read `flags`; from
`flags` onward use the target's order. In practice a host tool programming a
little-endian target can use `<` throughout. `payload_len` and each region's
`len` are authoritative for sizes — **never** the file size or the partition
size, which only bound what is legal to read (see "Padding" in `format.md`).

---

## 5. What your programmer must respect

1. **Erase first.** NOR flash only clears bits on erase. Erase whole sectors
   covering at least `image.size`; erasing the entire partition is simplest and
   makes the trailing bytes read as `0xff`, matching the padding.
2. **Honour the write alignment.** `placement.write_alignment` is the multiple
   the image is already padded to; if your flash needs a coarser granularity
   (some QSPI parts want 256-byte pages), rebuild with
   `extdictgen.py --pad-to 256` or pad in your tool — trailing `0xff` is always
   safe.
3. **Check the size.** `image.size <= placement.partition_size`. The build
   already enforces this when it knows the partition, but a tool that pairs
   artefacts from different builds should re-check.
4. **Write at the partition base**, not at a link address (§2).
5. **Do not byte-swap anything.** The image is written in the target's byte
   order by the generator; it is an opaque blob to the programmer.
6. **Do not compress or transform it.** The device reads it in place.

---

## 6. Verifying, in three escalating levels

| Level | Check | Catches | Cost |
|---|---|---|---|
| 1 | read 4 bytes at the partition offset, expect `5A 58 44 31` (`ZXD1`) | wrong offset, failed erase, dead bus | one 4-byte read |
| 2 | read the whole image back, recompute `sha256`, compare to the manifest | partial writes, bit errors, wrong file | one full read |
| 3 | boot and read the console banner | the pairing is actually correct | one boot |

Level 3 is the real acceptance test, because it is the only one that proves the
dictionary matches *this* firmware. The module prints exactly one banner line
after its first log message:

```
extdict: dictionary ready, build 'v4.4.0-12086-g86dd2f3b0', id 0x896ea87f89bd7856, expected 0x896ea87f89bd7856
```

A production tester should assert on `dictionary ready` and on the two ids being
equal. The other states are `dictionary missing` (no or invalid image),
`dictionary build mismatch` (valid image, wrong build), and
`dictionary i/o error` (the flash did not answer). Each is a distinct, greppable
failure signature.

---

## 7. Bypassing the generator entirely

The format is open and the payload is just an ELF section, so a tool can build
the image itself. Two facts are all you need — and one trap.

**The trap:** plain `objcopy -O binary` returns an **empty file**, silently. The
section is deliberately non-`ALLOC` (that is what keeps it out of the firmware
image), and `-O binary` emits only allocatable sections. Force the flag:

```sh
arm-zephyr-eabi-objcopy -O binary --only-section=log_strings \
    --set-section-flags log_strings=alloc,load \
    zephyr.elf log_strings.bin      # 14464 bytes, verified byte-identical
                                    # to the payload extdictgen.py embeds
```

The matching link geometry comes from the linker symbols:

```sh
arm-zephyr-eabi-nm zephyr.elf | grep log_strings_list
# 00100000 N _log_strings_list_start   -> region base
# 00103880 N _log_strings_list_end     -> base + length
```

Wrap those bytes in the 64-byte header plus one region entry per `format.md` and
you have a valid image. The build version string for `build_id` is the
`BUILD_VERSION` define in `<build>/zephyr/include/generated/zephyr/version.h`,
hashed with FNV-1a-64 (offset `0xcbf29ce484222325`, prime `0x100000001b3`) over
the exact characters of that token.

Doing this is entirely reasonable if your build system already parses ELFs. The
only thing you give up is the manifest, which you would then generate yourself.

---

## 8. Production and CI recipes

**Archive by build id.** Keep `zephyr.hex`, `log_dict.bin` and `log_dict.json`
as one unit named after `identity.build_id`. Firmware and dictionary are a
matched pair; anything that can ship them apart will eventually ship them
mismatched.

**Field updates.** Updating the application without the dictionary produces a
device that boots, runs and logs placeholders. If your DFU flow can update the
app alone, either include the dictionary partition in the update or gate the
update on the dictionary being refreshed too. A dictionary is small
(~15 KB here) and compresses well.

**CI assertion.** A cheap regression guard, no hardware needed:

```sh
python3 - <<'EOF'
import json, hashlib, pathlib
m = json.load(open('build/zephyr/log_dict.json'))
img = pathlib.Path('build/zephyr') / m['image']['file']
data = img.read_bytes()
assert len(data) == m['image']['size']
assert hashlib.sha256(data).hexdigest() == m['image']['sha256']
assert data[:4] == b'ZXD1'
ps = m['placement']['partition_size']
assert ps is None or len(data) <= int(ps, 16), 'dictionary outgrew its partition'
print('dictionary ok:', m['identity']['build_string'], m['identity']['build_id'])
EOF
```

**Bring-up without custom tooling.** Before your programmer exists, the shell
route in `flashing.md` (`CONFIG_FLASH_SHELL` + `scripts/extdict_load.py`)
provisions a board over the console with no debugger at all. One measured
constraint: the transfer only completes reliably while the application is
quiescent — idle, it moves 14.8 kB in 2 s; with the application loop running it
stalls, and the workaround is `--chunk 128 --chunk-delay 0.05` (~2.5 kB/s, 9 s).
Provision straight after a reset, or from a bring-up build that does not start
the application. See "The application must be quiescent" in `flashing.md`.
