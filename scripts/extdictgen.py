#!/usr/bin/env python3
#
# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
#
# SPDX-License-Identifier: MIT OR Apache-2.0

"""
extdict dictionary image generator.

Copies the byte-exact contents of one or more ELF sections (normally
'log_strings', which CONFIG_LOG_FMT_SECTION_STRIP keeps out of the firmware
image) into a small self-describing image that the device reads from external
flash. Because Zephyr identifies every log string by its link-time address,
'address - region.base' is a direct byte offset into the payload, so no index
is emitted; see doc/format.md for the binary layout.

Optionally emits the same image as Intel HEX at an absolute programming
address and merges it with the application HEX for one-shot flashing.

Two read-only modes are available as well: --dump prints a parsed view of an
existing image, and --verify-image checks one against the ELF it should have
been built from.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import struct
import sys
import zlib

from elftools.elf.elffile import ELFFile
from intelhex import AddressOverlapError, IntelHex

# Image constants - keep in sync with src/log_extdict_internal.h.
MAGIC = b'ZXD1'
VERSION = 1
HEADER_LEN = 64
BUILD_STR_SZ = 24
REGION_ENTRY_SZ = 16
MAX_REGIONS = 8
PAYLOAD_ALIGN = 256

FLAG_BIG_ENDIAN = 0x1
FLAG_HAS_CRC = 0x2

# magic, version, header_len, flags, build_id, payload_crc32, payload_len,
# region_count, reserved0, build_str, reserved1
HDR_FMT = '4sHHIQIIB3s24s8s'
REGION_FMT = 'IIII'

FNV64_OFFSET = 0xcbf29ce484222325
FNV64_PRIME = 0x100000001b3
FNV64_MASK = 0xffffffffffffffff

DEFAULT_SECTIONS = ['log_strings']

# Trailing padding: 0xff is the erased state of NOR flash, so a padded image
# and the same image written into a freshly erased partition read back alike.
PAD_BYTE = b'\xff'
DEFAULT_PAD_TO = 4
# No flash write-block size comes anywhere near this; the bound only keeps a
# typo such as '--pad-to 0x10000000' from allocating a huge buffer.
MAX_PAD_TO = 1 << 24

logger = logging.getLogger('extdictgen')


class GenError(Exception):
    """Fatal, user-facing generator error."""


class Region:
    """One ELF section destined for the image."""

    def __init__(self, name, base, data):
        self.name = name
        self.base = base
        self.data = data
        self.file_off = 0

    @property
    def len(self):
        return len(self.data)


class ImageInfo:
    """Parsed view of an on-disk image, as produced by parse_image()."""

    def __init__(self, size):
        self.size = size
        self.endian = '<'
        self.version = 0
        self.header_len = 0
        self.flags = 0
        self.build_id = 0
        self.build_str = ''
        self.crc = 0
        self.payload_len = 0
        self.region_count = 0
        # (base, len, file_off, status) per region-table entry.
        self.regions = []
        self.payload = b''
        self.trailing = 0
        # Problems reported before / after the per-region lines, so --dump
        # prints them next to what they refer to.
        self.pre_problems = []
        self.post_problems = []
        self.ok = True

    @property
    def big_endian(self):
        return bool(self.flags & FLAG_BIG_ENDIAN)


def fnv1a64(data):
    """FNV-1a 64-bit over raw bytes; must match extdict_fnv1a64()."""
    h = FNV64_OFFSET

    for b in data:
        h = ((h ^ b) * FNV64_PRIME) & FNV64_MASK

    return h


def encode_build_str(text):
    """Truncate a build version string to what the build_str field holds."""
    return text.encode('utf-8')[:BUILD_STR_SZ - 1]


def decode_build_str(raw):
    """Render a stored build_str field the way the device would read it."""
    return raw.split(b'\x00', 1)[0].decode('utf-8', errors='replace')


def auto_int(text):
    """argparse type accepting decimal, 0x..., 0o... and 0b... integers."""
    try:
        return int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not an integer") from None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Generate an extdict dictionary image from a Zephyr ELF binary.")

    parser.add_argument('elffile', nargs='?',
                        help="Zephyr ELF binary (optional in --dump mode)")
    parser.add_argument('--out-bin', metavar='PATH',
                        help="dictionary image to write")
    parser.add_argument('--build-header', metavar='PATH',
                        help="header holding '#define BUILD_VERSION ...' (zephyr/version.h)")
    parser.add_argument('--build-id-str', metavar='STR',
                        help="build version string, used verbatim; overrides --build-header")
    parser.add_argument('--section', metavar='NAME', action='append',
                        help="ELF section to embed, repeatable "
                             f"(default: {' '.join(DEFAULT_SECTIONS)})")
    parser.add_argument('--out-hex', metavar='PATH',
                        help="also write the image as Intel HEX (needs --hex-addr)")
    parser.add_argument('--hex-addr', metavar='ADDR', type=auto_int,
                        help="absolute address the image is programmed at")
    parser.add_argument('--merge-hex', metavar='APP_HEX',
                        help="application HEX to merge the dictionary into")
    parser.add_argument('--out-merged-hex', metavar='PATH',
                        help="merged HEX to write (needs --merge-hex)")
    parser.add_argument('--pad-to', metavar='N', type=auto_int, default=DEFAULT_PAD_TO,
                        help="pad the image with 0xff up to a multiple of N bytes "
                             f"(default: {DEFAULT_PAD_TO}, 1 disables). Set it to the "
                             "flash write-block size to make the image directly "
                             "acceptable to the shell's 'flash load' command")
    parser.add_argument('--out-manifest', metavar='PATH',
                        help="write a JSON descriptor of the image and its "
                             "programming parameters, for custom flashing tools")
    parser.add_argument('--partition-offset', metavar='OFF', type=auto_int,
                        help="offset of the dictionary partition within its flash "
                             "device; recorded in the manifest")
    parser.add_argument('--partition-device', metavar='NAME',
                        help="devicetree name of the flash device holding the "
                             "partition; recorded in the manifest")
    parser.add_argument('--max-size', metavar='BYTES', type=auto_int,
                        help='error when the image exceeds this size '
                             '(the dictionary partition size)')
    parser.add_argument('--allow-empty', action='store_true',
                        help="emit a valid image with no regions when a section is missing")
    parser.add_argument('--dump', metavar='IMAGE', nargs='?', const='',
                        help="print a parsed view of an existing image and exit")
    parser.add_argument('--verify-image', metavar='IMAGE',
                        help="check an existing image against the ELF it should "
                             "have been built from, and exit")
    parser.add_argument('-v', '--verbose', action='store_true',
                        help="print more information")

    args = parser.parse_args(argv)

    if args.dump is not None and args.verify_image is not None:
        parser.error("--dump and --verify-image are mutually exclusive")

    if args.verify_image is not None:
        if not args.elffile:
            parser.error("--verify-image needs the ELF binary to compare against")
    elif args.dump is None:
        if not args.elffile:
            parser.error("the ELF binary is required unless --dump is given")
        if not args.out_bin:
            parser.error("--out-bin is required")
        if args.out_hex and args.hex_addr is None:
            parser.error("--out-hex requires --hex-addr")
        if args.merge_hex and args.hex_addr is None:
            parser.error("--merge-hex requires --hex-addr")
        if bool(args.merge_hex) != bool(args.out_merged_hex):
            parser.error("--merge-hex and --out-merged-hex must be used together")
        if args.hex_addr is not None and not (args.out_hex or args.merge_hex):
            parser.error("--hex-addr requires --out-hex or --merge-hex")

    if not 1 <= args.pad_to <= MAX_PAD_TO:
        parser.error(f"--pad-to must be between 1 and {MAX_PAD_TO}")

    if not args.section:
        args.section = list(DEFAULT_SECTIONS)

    return args


def build_version_string(args):
    """Resolve the build version string: --build-id-str, else --build-header."""
    if args.build_id_str is not None:
        return args.build_id_str

    if not args.build_header:
        logger.info("no build version given, build_id will be 0")
        return ''

    try:
        with open(args.build_header, encoding='utf-8', errors='replace') as f:
            for line in f:
                # Same shape as zephyr's scripts/logging/dictionary/database_gen.py;
                # the token is taken verbatim, matching STRINGIFY(BUILD_VERSION).
                match = re.match(r'\s*#define\s+BUILD_VERSION\s+(.*)', line)
                if match:
                    return match.group(1).strip()
    except OSError as err:
        raise GenError(f"cannot read build header '{args.build_header}': {err}") from None

    logger.warning("no BUILD_VERSION in '%s', build_id will be 0", args.build_header)

    return ''


def read_elf(path, names, allow_empty):
    """Open the ELF and return (big_endian, regions)."""
    try:
        with open(path, 'rb') as f:
            elf = ELFFile(f)
            return not elf.little_endian, collect_regions(elf, names, allow_empty)
    except GenError:
        raise
    except OSError as err:
        raise GenError(f"cannot read ELF '{path}': {err}") from None
    except Exception as err:
        raise GenError(f"'{path}' is not a valid ELF file: {err}") from None


def collect_regions(elf, names, allow_empty):
    """Collect one region per requested section name, in the requested order."""
    regions = []
    wanted = []

    for name in names:
        if name in wanted:
            logger.info("section '%s' requested more than once, ignoring the repeat", name)
            continue
        wanted.append(name)

    for name in wanted:
        found = [s for s in elf.iter_sections() if s.name == name]

        # Sections are deliberately not filtered on SHF_ALLOC: under
        # CONFIG_LOG_FMT_SECTION_STRIP log_strings is PROGBITS but not
        # allocated, which is exactly the case this tool exists for.
        if len(found) > 1:
            raise GenError(f"ELF contains {len(found)} sections named '{name}'")

        if not found:
            if allow_empty:
                logger.warning("section '%s' not found, continuing (--allow-empty)", name)
                continue
            raise GenError(f"section '{name}' not found in the ELF "
                           f"(is CONFIG_LOG_FMT_SECTION enabled?)")

        sect = found[0]

        if sect['sh_type'] == 'SHT_NOBITS':
            raise GenError(f"section '{name}' is SHT_NOBITS and has no contents")

        data = sect.data()
        if not data:
            if allow_empty:
                logger.warning("section '%s' is empty, skipping it (--allow-empty)", name)
                continue
            raise GenError(f"section '{name}' is empty")

        base = sect['sh_addr']
        # base and len are stored in separate uint32 fields and the sum is never
        # stored, so a region may end exactly at 2^32. Both readers agree:
        # parse_image() below and log_extdict_core.c fault only on
        # base + len > 2^32. Using 0xffffffff here rejected a legal geometry.
        if base + len(data) > (1 << 32):
            raise GenError(f"section '{name}' at 0x{base:x} does not fit the "
                           f"32-bit region fields")
        if base == 0:
            logger.warning("section '%s' has address 0; on-target lookups of "
                           "low addresses will be ambiguous", name)

        regions.append(Region(name, base, data))
        logger.info("section '%s': base 0x%08x, %d bytes", name, base, len(data))

    if len(regions) > MAX_REGIONS:
        raise GenError(f"{len(regions)} regions requested, the format allows {MAX_REGIONS}")

    for i, a in enumerate(regions):
        for b in regions[i + 1:]:
            if a.base < b.base + b.len and b.base < a.base + a.len:
                raise GenError(f"sections '{a.name}' and '{b.name}' overlap in "
                               f"the target address space")

    return regions


def build_image(regions, build_id, build_str, big_endian):
    """Serialize header, region table and payload into the final image."""
    endian = '>' if big_endian else '<'

    off = HEADER_LEN + len(regions) * REGION_ENTRY_SZ
    if regions:
        off = (off + PAYLOAD_ALIGN - 1) & ~(PAYLOAD_ALIGN - 1)

    payload = bytearray()
    for region in regions:
        region.file_off = off + len(payload)
        payload += region.data

    flags = FLAG_HAS_CRC | (FLAG_BIG_ENDIAN if big_endian else 0)

    raw = encode_build_str(build_str)

    hdr = struct.pack(endian + HDR_FMT, MAGIC, VERSION, HEADER_LEN, flags,
                      build_id, zlib.crc32(payload), len(payload), len(regions),
                      b'\x00' * 3, raw, b'\x00' * 8)
    assert len(hdr) == HEADER_LEN

    table = b''.join(struct.pack(endian + REGION_FMT, r.base, r.len, r.file_off, 0)
                     for r in regions)

    image = bytearray(hdr + table)
    image += b'\x00' * (off - len(image))
    image += payload

    return bytes(image)


def pad_image(image, pad_to):
    """Pad the image up to a multiple of pad_to bytes with 0xff.

    Appending to the image is safe by construction: every meaningful byte is
    located through the region table's file_off/len, and payload_crc32 covers
    the region payloads only (see build_image()), so neither that CRC nor
    payload_len changes. The point is provisioning - Zephyr's flash shell
    'flash load <dev> <addr> <size>' rejects a size that is not a multiple of
    the device's write-block size.
    """
    if pad_to <= 1:
        return image

    return image + PAD_BYTE * (-len(image) % pad_to)


def write_file(path, data):
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
        with open(path, 'wb') as f:
            f.write(data)
    except OSError as err:
        raise GenError(f"cannot write '{path}': {err}") from None


def write_hex(image, addr, out_hex, merge_hex, out_merged_hex):
    """Emit the image as Intel HEX and optionally merge it into the app HEX."""
    if addr < 0 or addr + len(image) > 1 << 32:
        raise GenError(
            f"hex address 0x{addr:x} + {len(image)} byte image does not fit "
            "the 32-bit Intel HEX address space")

    dict_hex = IntelHex()
    dict_hex.frombytes(image, offset=addr)

    if out_hex:
        try:
            dict_hex.write_hex_file(out_hex)
        except OSError as err:
            raise GenError(f"cannot write '{out_hex}': {err}") from None
        logger.info("wrote %s at 0x%08x", out_hex, addr)

    if not merge_hex:
        return

    try:
        merged = IntelHex(merge_hex)
    except OSError as err:
        raise GenError(f"cannot read '{merge_hex}': {err}") from None
    except Exception as err:
        raise GenError(f"'{merge_hex}' is not a valid Intel HEX file: {err}") from None

    try:
        merged.merge(dict_hex, overlap='error')
    except AddressOverlapError as err:
        raise GenError(f"dictionary at 0x{addr:08x} overlaps '{merge_hex}': {err}") from None

    try:
        merged.write_hex_file(out_merged_hex)
    except OSError as err:
        raise GenError(f"cannot write '{out_merged_hex}': {err}") from None
    logger.info("wrote %s (%s + dictionary)", out_merged_hex, merge_hex)


def write_manifest(args, image, regions, build_id, version_str, big_endian,
                   body_len, pad_len):
    """Emit a JSON descriptor for third-party flashing tools.

    Everything a programmer needs to place this image correctly, so it never
    has to parse the devicetree, the .config or the image itself. Keep the
    schema additive: consumers must ignore unknown keys and check
    manifest_version.
    """
    manifest = {
        'manifest_version': 1,
        'image': {
            'file': os.path.basename(args.out_bin),
            'size': len(image),
            'body_size': body_len,
            'pad_size': pad_len,
            'pad_byte': '0xff',
            'sha256': hashlib.sha256(image).hexdigest(),
            'magic': 'ZXD1',
            'format_version': VERSION,
            'endianness': 'big' if big_endian else 'little',
        },
        'identity': {
            'build_id': f'0x{build_id:016x}',
            'build_string': version_str,
            'payload_crc32': f'0x{zlib.crc32(b"".join(r.data for r in regions)):08x}',
        },
        # Where the bytes go. offset is within the flash DEVICE; absolute_address
        # is only meaningful when that device is memory-mapped.
        'placement': {
            'partition_label': 'log_dict_partition',
            'partition_device': args.partition_device,
            'partition_offset': (f'0x{args.partition_offset:x}'
                                 if args.partition_offset is not None else None),
            'partition_size': (f'0x{args.max_size:x}'
                               if args.max_size is not None else None),
            'absolute_address': (f'0x{args.hex_addr:08x}'
                                 if args.hex_addr is not None else None),
            'write_alignment': args.pad_to,
        },
        # Link-time addresses the image describes. Independent of placement:
        # a tool never needs these, the device uses them for lookup.
        'regions': [
            {
                'section': r.name,
                'link_base': f'0x{r.base:08x}',
                'length': r.len,
            } for r in regions
        ],
    }

    try:
        directory = os.path.dirname(os.path.abspath(args.out_manifest))
        os.makedirs(directory, exist_ok=True)
        with open(args.out_manifest, 'w') as f:
            json.dump(manifest, f, indent=2, sort_keys=False)
            f.write('\n')
    except OSError as err:
        raise GenError(f"cannot write '{args.out_manifest}': {err}") from None

    logger.info("wrote %s", args.out_manifest)


def generate(args):
    version_str = build_version_string(args)
    build_id = fnv1a64(version_str.encode('utf-8')) if version_str else 0

    big_endian, regions = read_elf(args.elffile, args.section, args.allow_empty)

    image = build_image(regions, build_id, version_str, big_endian)

    # Pad before the size check and before the HEX conversion, so --max-size
    # judges what is actually written and every output holds the same bytes.
    body_len = len(image)
    image = pad_image(image, args.pad_to)
    pad_len = len(image) - body_len

    if args.max_size is not None and len(image) > args.max_size:
        detail = (f" ({body_len} B image + {pad_len} B padding to a "
                  f"{args.pad_to} B multiple)" if pad_len else "")
        raise GenError(
            f"image is {len(image)} bytes{detail} but the dictionary partition "
            f"holds {args.max_size}; grow the log_dict_partition")

    write_file(args.out_bin, image)

    if args.out_manifest:
        write_manifest(args, image, regions, build_id, version_str, big_endian,
                       body_len, pad_len)

    if args.out_hex or args.merge_hex:
        write_hex(image, args.hex_addr, args.out_hex, args.merge_hex, args.out_merged_hex)

    names = ','.join(r.name for r in regions) if regions else '<none>'
    payload_len = sum(r.len for r in regions)
    pad_note = (f" (incl. {pad_len} B 0xff pad to a {args.pad_to} B multiple)"
                if args.pad_to > 1 else "")
    print(f"extdictgen: {names}: {payload_len} B payload, {len(image)} B image"
          f"{pad_note}, {len(regions)} region(s), build_id 0x{build_id:016x} "
          f"'{version_str}'{' [big-endian]' if big_endian else ''}")


def parse_image(image):
    """Parse and validate an image; see ImageInfo for what comes back.

    Raises GenError only when nothing can be parsed at all; a merely invalid
    image comes back with ok False and the reasons in pre_problems /
    post_problems.
    """
    info = ImageInfo(len(image))

    if len(image) < HEADER_LEN:
        raise GenError(f"only {len(image)} bytes, too short for a header")

    if image[:4] != MAGIC:
        raise GenError(f"bad magic {image[:4]!r}, expected {MAGIC!r}")

    # The endianness flag lives in a field whose own endianness it describes,
    # so probe with the fixed version/header_len fields instead.
    for endian in ('<', '>'):
        version, header_len = struct.unpack_from(endian + 'HH', image, 4)
        if version == VERSION and header_len == HEADER_LEN:
            break
    else:
        raise GenError("unrecognized version/header_len, not an extdict v1 image")

    info.endian = endian
    (_, info.version, info.header_len, info.flags, info.build_id, info.crc,
     info.payload_len, info.region_count, _, raw_str, _) = struct.unpack_from(
        endian + HDR_FMT, image, 0)

    info.build_str = decode_build_str(raw_str)

    # Reported by the caller's endianness line rather than as a problem line.
    if (endian == '>') != info.big_endian:
        info.ok = False

    # Mirror the device-side checks in log_extdict_core.c so 'ok' means
    # 'a target with enough LOG_EXTDICT_MAX_REGIONS would serve this image'.
    if info.version != VERSION or info.header_len != HEADER_LEN:
        info.pre_problems.append(
            'version/header_len differ from what this tool understands')
        info.ok = False
    if info.region_count > MAX_REGIONS:
        info.pre_problems.append(f'region_count {info.region_count} exceeds '
                                 f'the format limit of {MAX_REGIONS}')
        info.ok = False

    payload = bytearray()
    # Everything past this is padding: no region refers to it.
    data_end = info.header_len + info.region_count * REGION_ENTRY_SZ

    for i in range(info.region_count):
        off = info.header_len + i * REGION_ENTRY_SZ
        if off + REGION_ENTRY_SZ > len(image):
            raise GenError("region table runs past the end of the image")
        base, length, file_off, _ = struct.unpack_from(endian + REGION_FMT, image, off)
        end = file_off + length
        status = 'ok'
        if length == 0 or file_off < info.header_len or base + length > 1 << 32:
            status = 'INVALID'
            info.ok = False
        elif end > len(image):
            status = 'TRUNCATED'
            info.ok = False
        else:
            payload += image[file_off:end]
            data_end = max(data_end, end)
        info.regions.append((base, length, file_off, status))

    info.payload = bytes(payload)

    if len(payload) != info.payload_len:
        info.post_problems.append(f'payload_len {info.payload_len} != '
                                  f'{len(payload)} bytes of region data')
        info.ok = False
    elif info.flags & FLAG_HAS_CRC:
        actual = zlib.crc32(payload)
        if actual != info.crc:
            info.post_problems.append(f'crc32 mismatch: stored 0x{info.crc:08x}, '
                                      f'actual 0x{actual:08x}')
            info.ok = False

    # Trailing bytes are padding and are not an error: the format tolerates
    # them and readers must size everything from payload_len / region len.
    # Only claim that for an image whose regions all parsed - with a bad
    # region table there is no 'last region' to measure from.
    if all(r[3] == 'ok' for r in info.regions):
        info.trailing = max(0, len(image) - data_end)

    return info


def parse_image_file(path):
    """Read and parse an image file, tagging parse failures with the path."""
    try:
        with open(path, 'rb') as f:
            image = f.read()
    except OSError as err:
        raise GenError(f"cannot read '{path}': {err}") from None

    try:
        return parse_image(image)
    except GenError as err:
        raise GenError(f"'{path}': {err}") from None


def dump(path):
    """Print a parsed view of an existing image; returns a shell exit code."""
    info = parse_image_file(path)

    print(f"file          : {path} ({info.size} bytes)")
    print(f"magic/version : ZXD1 v{info.version}, header_len {info.header_len}")
    print(f"endianness    : {'big' if info.big_endian else 'little'} "
          f"({'matches' if (info.endian == '>') == info.big_endian else 'MISMATCHES'}"
          f" the layout)")
    print(f"flags         : 0x{info.flags:08x}")
    print(f"build_id      : 0x{info.build_id:016x}  '{info.build_str}'")
    print(f"payload       : {info.payload_len} bytes, crc32 0x{info.crc:08x} "
          f"({'valid' if info.flags & FLAG_HAS_CRC else 'not valid'})")
    print(f"regions       : {info.region_count}")
    if info.trailing:
        print(f"padding       : {info.trailing} trailing bytes past the last "
              f"region (ignored by readers)")

    for problem in info.pre_problems:
        print(f'  {problem}')

    for i, (base, length, file_off, status) in enumerate(info.regions):
        print(f"  [{i}] base 0x{base:08x}..0x{base + length:08x} len {length} "
              f"file_off {file_off} ({status})")

    for problem in info.post_problems:
        print(f'  {problem}')

    print(f"status        : {'ok' if info.ok else 'INVALID'}")

    return 0 if info.ok else 1


def verify_image(args):
    """Check an image against the ELF it should have been built from.

    Structural validity is the same judgement --dump makes; on top of that
    the region geometry, the payload bytes and the build identity have to
    agree with the ELF. Trailing padding is reported, never faulted.
    """
    path = args.verify_image
    info = parse_image_file(path)

    version_str = build_version_string(args)
    want_id = fnv1a64(version_str.encode('utf-8')) if version_str else 0

    big_endian, regions = read_elf(args.elffile, args.section, args.allow_empty)
    want_payload = b''.join(r.data for r in regions)

    ok = info.ok

    print(f"image         : {path} ({info.size} bytes)")
    print(f"elf           : {args.elffile}")
    print(f"structure     : {'ok' if info.ok else 'INVALID (run --dump for details)'}")

    match = info.big_endian == big_endian
    ok = ok and match
    print(f"endianness    : image {'big' if info.big_endian else 'little'}, "
          f"elf {'big' if big_endian else 'little'} "
          f"({'match' if match else 'MISMATCH'})")

    if args.build_id_str is None and not args.build_header:
        print(f"build_id      : 0x{info.build_id:016x} '{info.build_str}' "
              f"(not checked, pass --build-header or --build-id-str)")
    else:
        match = info.build_id == want_id
        ok = ok and match
        print(f"build_id      : 0x{info.build_id:016x} '{info.build_str}' vs "
              f"0x{want_id:016x} '{decode_build_str(encode_build_str(version_str))}' "
              f"({'match' if match else 'MISMATCH'})")

    match = len(info.regions) == len(regions)
    ok = ok and match
    print(f"regions       : {len(info.regions)} in image, {len(regions)} from ELF "
          f"({'match' if match else 'MISMATCH'})")

    for i, want in enumerate(regions):
        if i >= len(info.regions):
            print(f"  [{i}] {want.name} base 0x{want.base:08x} len {want.len} "
                  f"(MISSING from the image)")
            ok = False
            continue
        base, length, _, _ = info.regions[i]
        match = base == want.base and length == want.len
        ok = ok and match
        print(f"  [{i}] {want.name} base 0x{base:08x} len {length} vs ELF "
              f"base 0x{want.base:08x} len {want.len} "
              f"({'match' if match else 'MISMATCH'})")

    match = info.payload == want_payload
    ok = ok and match
    print(f"payload       : {len(info.payload)} bytes in image, "
          f"{len(want_payload)} bytes from ELF "
          f"({'byte-identical' if match else 'DIFFERS'})")
    if not match:
        common = min(len(info.payload), len(want_payload))
        first = next((i for i in range(common)
                      if info.payload[i] != want_payload[i]), common)
        print(f"  first difference at payload offset {first}")

    if info.trailing:
        print(f"padding       : {info.trailing} trailing bytes past the last "
              f"region (ignored by readers)")

    print(f"result        : {'ok' if ok else 'MISMATCH'}")

    return 0 if ok else 1


def main(argv=None):
    args = parse_args(argv)

    logging.basicConfig(format='extdictgen: %(levelname)s: %(message)s',
                        level=logging.INFO if args.verbose else logging.WARNING)

    if args.verify_image is not None:
        return verify_image(args)

    if args.dump is not None:
        image = args.dump or args.elffile
        if not image:
            print("extdictgen: error: --dump needs an image path", file=sys.stderr)
            return 2
        return dump(image)

    generate(args)

    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except GenError as exc:
        print(f"extdictgen: error: {exc}", file=sys.stderr)
        sys.exit(1)
