# extdict dictionary image format, version 1

One file/partition image: a fixed 64-byte header, a region table, then the
raw payload. All multi-byte fields are little-endian unless header flag bit 0
is set (big-endian target); the image is always written in the *target's*
endianness by the generator.

The payload of a region is a **verbatim copy of one ELF section's bytes**
(normally `log_strings`). Because Zephyr identifies every log string by its
link-time address, `address - region.base` is a direct byte offset into the
payload: the section layout itself is the index. Lookup therefore needs zero
RAM tables and reads only the string bytes themselves.

## Header (offset 0, 64 bytes)

| off | size | field         | meaning                                                       |
|-----|------|---------------|---------------------------------------------------------------|
| 0   | 4    | magic         | ASCII `Z X D 1` (0x5A 0x58 0x44 0x31)                         |
| 4   | 2    | version       | 1                                                             |
| 6   | 2    | header_len    | 64                                                            |
| 8   | 4    | flags         | bit0: target is big-endian; bit1: payload_crc32 is valid      |
| 12  | 8    | build_id      | FNV-1a-64 of the build version string; 0 = unknown            |
| 20  | 4    | payload_crc32 | IEEE CRC-32 over all region payloads, in region-table order   |
| 24  | 4    | payload_len   | total payload bytes (sum of region lens)                      |
| 28  | 1    | region_count  | 1..8                                                          |
| 29  | 3    | reserved      | 0                                                             |
| 32  | 24   | build_str     | human-readable build id, NUL-terminated/padded, may truncate  |
| 56  | 8    | reserved      | 0                                                             |

## Region table (offset 64, region_count x 16 bytes)

| off | size | field    | meaning                                        |
|-----|------|----------|------------------------------------------------|
| +0  | 4    | base     | target address of the section's first byte     |
| +4  | 4    | len      | section length in bytes                        |
| +8  | 4    | file_off | payload offset of this region within the image |
| +12 | 4    | reserved | 0                                              |

The generator aligns the first region's `file_off` to 256 bytes. Regions do
not overlap in either address space or file space.

## Padding

The format tolerates trailing bytes, by construction: every meaningful byte is
located through the region table's `file_off`/`len`, and `payload_crc32` covers
the region payloads only. A reader must therefore take every size from
`payload_len` and the region `len` fields, **never** from the file size or the
partition size - those only bound what is legal to read. `extdictgen.py --dump`
reports trailing bytes as padding and still calls such an image valid.

`extdictgen.py --pad-to N` (default 4) pads the emitted image up to a multiple
of N bytes with `0xff`, the erased state of NOR flash. The reason is
provisioning: Zephyr's flash shell `flash load <device> <address> <size>`
refuses a size that is not a multiple of the flash device's write-block size,
so padding to that value makes the image directly loadable. Padding changes
neither `payload_crc32` nor `payload_len`, so a padded image and an unpadded
one from the same build are interchangeable on the device.

## Lookup

```
for r in regions:
    if r.base <= addr < r.base + r.len:
        read at r.file_off + (addr - r.base), chunked, until NUL
        (never past the region end; caller's buffer caps the length)
```

## Identity binding

`build_id` = FNV-1a-64 (offset 0xcbf29ce484222325, prime 0x100000001b3) over
the exact bytes of the `BUILD_VERSION` string (e.g. `v4.4.0-12086-g86dd2f3b0295`).
The firmware computes the same hash at runtime from its compiled-in
`STRINGIFY(BUILD_VERSION)`; on mismatch the module reports state MISMATCH and,
depending on `CONFIG_LOG_EXTDICT_REQUIRE_BUILD_ID_MATCH`, either refuses to
decode or decodes with a warning banner. This catches "different build", not
"same version string, different link" - the additional base/len region check
against the firmware's `_log_strings_list_start/_end` narrows that hole when
`CONFIG_LOG_FMT_SECTION_STRIP` is active.

## Versioning rules

Readers must reject images whose magic or version they do not know, must use
`header_len` to find the region table, and must ignore reserved fields.
New optional fields go into the reserved areas; incompatible layout changes
bump `version`.
