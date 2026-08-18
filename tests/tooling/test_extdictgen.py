#
# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
#
# SPDX-License-Identifier: MIT OR Apache-2.0

"""Host-tool tests for scripts/extdictgen.py.

The generator is the only thing that writes the on-flash image format, so
these tests read doc/format.md and doc/tooling.md as the contract and check
the produced bytes against it *independently*: every header and region-table
field is decoded here at its documented offset with a locally written
struct format, never with the generator's own HDR_FMT/REGION_FMT. A typo
that is shared by the tool and the test would otherwise pass.

Inputs are synthetic ELF files assembled byte by byte by make_elf() below
(pyelftools reads ELFs but cannot write them), which is what makes the
awkward cases reachable at all - a big-endian target, a section at the top
of the 32-bit address space, SHT_NOBITS, duplicate section names, nine
sections. The real nRF5340 DK build is used on top of that, when present,
for the cases where realism is the point: the actual log_strings section,
the golden build_id from doc/tooling.md, and merging into the real
application HEX.

Both entry points are exercised: the module is imported for the pure
functions and for main(), and the CLI is driven through subprocess for the
argument handling, the exit codes and the messages users see.
"""

import glob
import hashlib
import json
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from intelhex import IntelHex

MODULE_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = MODULE_DIR / 'scripts'
GEN_PY = SCRIPTS_DIR / 'extdictgen.py'

# pytest.ini puts scripts/ on sys.path; repeat it so this file also imports
# when it is run on its own, from another rootdir.
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extdictgen  # noqa: E402  (needs the sys.path entry above)


# --------------------------------------------------------------------------
# The format, restated from doc/format.md. Deliberately duplicated rather
# than imported from extdictgen: this is the contract under test.
# --------------------------------------------------------------------------

MAGIC = b'ZXD1'
FORMAT_VERSION = 1
HEADER_LEN = 64
REGION_ENTRY_SZ = 16
BUILD_STR_SZ = 24
MAX_REGIONS = 8
PAYLOAD_ALIGN = 256

FLAG_BIG_ENDIAN = 0x1
FLAG_HAS_CRC = 0x2

PAD_BYTE = 0xff
DEFAULT_PAD_TO = 4
MAX_PAD_TO = 1 << 24

FNV64_OFFSET = 0xcbf29ce484222325
FNV64_PRIME = 0x100000001b3
FNV64_MASK = (1 << 64) - 1

# Header field offsets, straight out of the table in doc/format.md.
OFF_MAGIC = 0
OFF_VERSION = 4
OFF_HEADER_LEN = 6
OFF_FLAGS = 8
OFF_BUILD_ID = 12
OFF_CRC32 = 20
OFF_PAYLOAD_LEN = 24
OFF_REGION_COUNT = 28
OFF_RESERVED0 = 29
OFF_BUILD_STR = 32
OFF_RESERVED1 = 56

# Region-table entry field offsets, relative to the entry.
R_BASE = 0
R_LEN = 4
R_FILE_OFF = 8
R_RESERVED = 12

# The version string of the reference nRF5340 DK build, and the build_id
# doc/tooling.md publishes for it. A golden vector for the whole hash path.
GOLDEN_BUILD_STR = 'v4.4.0-12086-g86dd2f3b0295'
GOLDEN_BUILD_ID = 0x896ea87f89bd7856

# Stand-in for a real log_strings section: NUL-separated format strings whose
# total length (41) is not a multiple of 4, 16 or 256, so padding and
# alignment behaviour is actually observable.
LOG_STRINGS = b'app: booted\x00app: value %d\x00app: %s failed\x00'


def fnv1a64(data):
    """FNV-1a-64 per doc/format.md, written here to check the tool's copy."""
    h = FNV64_OFFSET

    for b in data:
        h = ((h ^ b) * FNV64_PRIME) & FNV64_MASK

    return h


def u8(image, off):
    return image[off]


def u16(image, off, endian='<'):
    return struct.unpack_from(endian + 'H', image, off)[0]


def u32(image, off, endian='<'):
    return struct.unpack_from(endian + 'I', image, off)[0]


def u64(image, off, endian='<'):
    return struct.unpack_from(endian + 'Q', image, off)[0]


def header_of(image, endian='<'):
    """Decode the 64-byte header at the offsets doc/format.md specifies."""
    assert len(image) >= HEADER_LEN

    return {
        'magic': image[OFF_MAGIC:OFF_MAGIC + 4],
        'version': u16(image, OFF_VERSION, endian),
        'header_len': u16(image, OFF_HEADER_LEN, endian),
        'flags': u32(image, OFF_FLAGS, endian),
        'build_id': u64(image, OFF_BUILD_ID, endian),
        'payload_crc32': u32(image, OFF_CRC32, endian),
        'payload_len': u32(image, OFF_PAYLOAD_LEN, endian),
        'region_count': u8(image, OFF_REGION_COUNT),
        'reserved0': image[OFF_RESERVED0:OFF_RESERVED0 + 3],
        'build_str': image[OFF_BUILD_STR:OFF_BUILD_STR + BUILD_STR_SZ],
        'reserved1': image[OFF_RESERVED1:OFF_RESERVED1 + 8],
    }


def regions_of(image, endian='<'):
    """Decode the region table that follows the header."""
    count = u8(image, OFF_REGION_COUNT)
    table_off = u16(image, OFF_HEADER_LEN, endian)
    out = []

    for i in range(count):
        off = table_off + i * REGION_ENTRY_SZ
        out.append({
            'base': u32(image, off + R_BASE, endian),
            'len': u32(image, off + R_LEN, endian),
            'file_off': u32(image, off + R_FILE_OFF, endian),
            'reserved': u32(image, off + R_RESERVED, endian),
        })

    return out


def payload_of(image, endian='<'):
    """Concatenate the region payloads in region-table order."""
    return b''.join(image[r['file_off']:r['file_off'] + r['len']]
                    for r in regions_of(image, endian))


def patched(image, off, data):
    """Return image with data spliced in at off."""
    out = bytearray(image)
    out[off:off + len(data)] = data

    return bytes(out)


# --------------------------------------------------------------------------
# Synthetic ELF assembly.
# --------------------------------------------------------------------------

SHT_PROGBITS = 1
SHT_STRTAB = 3
SHT_NOBITS = 8
SHF_ALLOC = 0x2

ELF32_EHDR_SZ = 52
ELF32_SHENT_SZ = 40
ELF64_EHDR_SZ = 64
ELF64_SHENT_SZ = 64

EM_ARM = 40
EM_X86_64 = 62


def sect(name, data, addr=0, sh_type=SHT_PROGBITS, flags=SHF_ALLOC):
    return {'name': name, 'data': data, 'addr': addr, 'type': sh_type,
            'flags': flags}


def make_elf(sections, little=True, machine=EM_ARM, elfclass=32):
    """Assemble a minimal but valid ELF with the given sections.

    Layout: ELF header, section contents, .shstrtab, section header table.
    Only what pyelftools needs to enumerate sections and hand back their
    bytes - no program headers, no symbols. Both classes and both byte
    orders are supported because the generator has to cope with all four:
    Cortex-M and 32-bit RISC-V are the targets the string strip exists for,
    native_sim is x86-64, and the image inherits the target's endianness.
    """
    e = '<' if little else '>'
    ehdr_sz = ELF32_EHDR_SZ if elfclass == 32 else ELF64_EHDR_SZ
    shent_sz = ELF32_SHENT_SZ if elfclass == 32 else ELF64_SHENT_SZ

    # .shstrtab, with one entry per distinct name (duplicate section names
    # are a case under test, and they share a string-table entry).
    names = [s['name'] for s in sections] + ['.shstrtab']
    strtab = bytearray(b'\x00')
    name_off = {'': 0}
    for name in names:
        if name not in name_off:
            name_off[name] = len(strtab)
            strtab += name.encode() + b'\x00'

    body = bytearray()
    placed = []
    cur = ehdr_sz

    for s in sections:
        data = s.get('data', b'')
        if s.get('type', SHT_PROGBITS) == SHT_NOBITS:
            # NOBITS occupies address space but no file space.
            placed.append((s, cur, len(data)))
            continue
        placed.append((s, cur, len(data)))
        body += data
        cur += len(data)

    shstr_off = cur
    body += strtab
    cur += len(strtab)
    body += b'\x00' * (-cur % 8)
    cur += -cur % 8
    sh_off = cur
    sh_num = len(sections) + 2          # NULL entry + sections + .shstrtab

    ehdr = bytearray(b'\x7fELF')
    ehdr += bytes([1 if elfclass == 32 else 2, 1 if little else 2, 1, 0, 0])
    ehdr += b'\x00' * 7
    if elfclass == 32:
        ehdr += struct.pack(e + 'HHIIIIIHHHHHH',
                            2,              # e_type   = ET_EXEC
                            machine,        # e_machine
                            1,              # e_version
                            0,              # e_entry
                            0,              # e_phoff
                            sh_off,         # e_shoff
                            0,              # e_flags
                            ehdr_sz,        # e_ehsize
                            32,             # e_phentsize
                            0,              # e_phnum
                            shent_sz,
                            sh_num,
                            sh_num - 1)     # e_shstrndx -> .shstrtab
    else:
        ehdr += struct.pack(e + 'HHIQQQIHHHHHH',
                            2, machine, 1, 0, 0, sh_off, 0,
                            ehdr_sz, 56, 0, shent_sz, sh_num, sh_num - 1)
    assert len(ehdr) == ehdr_sz

    def shent(name, sh_type, flags, addr, offset, size, align=1):
        if elfclass == 32:
            return struct.pack(e + '10I', name_off[name], sh_type, flags, addr,
                               offset, size, 0, 0, align, 0)
        return struct.pack(e + 'IIQQQQIIQQ', name_off[name], sh_type, flags,
                           addr, offset, size, 0, 0, align, 0)

    table = shent('', 0, 0, 0, 0, 0, 0)
    for s, off, size in placed:
        table += shent(s['name'], s.get('type', SHT_PROGBITS),
                       s.get('flags', SHF_ALLOC), s.get('addr', 0), off, size)
    table += shent('.shstrtab', SHT_STRTAB, 0, 0, shstr_off, len(strtab))

    return bytes(ehdr) + bytes(body) + table


def make_image(regions, build_id=0, build_str=b'', flags=FLAG_HAS_CRC,
               version=FORMAT_VERSION, header_len=HEADER_LEN, endian='<',
               payload_len=None, crc=None, region_count=None,
               first_off=PAYLOAD_ALIGN, trailing=b''):
    """Assemble an image straight from doc/format.md, no generator involved.

    This is what doc/tooling.md section 7 tells a third party they may do,
    and it is also the only way to hand --dump a geometry the generator
    would never emit. Defaults produce a valid image; every field that a
    corruption test needs can be overridden.
    """
    payload = b''.join(data for _, data in regions)
    table = b''
    off = first_off
    for base, data in regions:
        table += struct.pack(endian + 'IIII', base, len(data), off, 0)
        off += len(data)

    hdr = struct.pack(
        endian + '4sHHIQIIB3s24s8s', MAGIC, version, header_len, flags,
        build_id, zlib.crc32(payload) if crc is None else crc,
        len(payload) if payload_len is None else payload_len,
        len(regions) if region_count is None else region_count,
        b'\x00' * 3, build_str[:BUILD_STR_SZ - 1], b'\x00' * 8)
    assert len(hdr) == HEADER_LEN

    image = bytearray(hdr + table)
    image += b'\x00' * (first_off - len(image))
    image += payload

    return bytes(image) + trailing


# --------------------------------------------------------------------------
# Running the tool.
# --------------------------------------------------------------------------

def run(*args, cwd=None):
    """Invoke the CLI exactly as a build system would."""
    argv = [sys.executable, str(GEN_PY)] + [str(a) for a in args]

    return subprocess.run(argv, capture_output=True, text=True, cwd=cwd)


def run_ok(*args, cwd=None):
    proc = run(*args, cwd=cwd)
    assert proc.returncode == 0, f'unexpected failure:\n{proc.stderr}'

    return proc


def run_fail(*args, cwd=None):
    """Run expecting a nonzero exit; returns the completed process."""
    proc = run(*args, cwd=cwd)
    assert proc.returncode != 0, (
        f'expected a failure, got rc=0:\n{proc.stdout}')

    return proc


def gen(tmp_path, elf, *extra, name='dict.bin'):
    """Generate an image and return (path, bytes)."""
    out = tmp_path / name
    run_ok(elf, '--out-bin', out, *extra)

    return out, out.read_bytes()


# --------------------------------------------------------------------------
# Fixtures.
# --------------------------------------------------------------------------

@pytest.fixture
def elf(tmp_path):
    """One log_strings section, the ordinary case."""
    path = tmp_path / 'syn.elf'
    path.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 0x00100000)]))

    return path


@pytest.fixture
def elf_two(tmp_path):
    """Two embeddable sections at non-overlapping addresses."""
    path = tmp_path / 'syn2.elf'
    path.write_bytes(make_elf([
        sect('log_strings', LOG_STRINGS, 0x00100000),
        sect('extra_strings', b'second region payload\x00', 0x00200000),
    ]))

    return path


@pytest.fixture
def version_h(tmp_path):
    """A stand-in for <build>/zephyr/include/generated/zephyr/version.h."""
    path = tmp_path / 'version.h'
    path.write_text(
        '/* generated */\n'
        '#define ZEPHYR_VERSION_CODE 263168\n'
        f'#define BUILD_VERSION {GOLDEN_BUILD_STR}\n'
        '#define KERNEL_VERSION_STRING "4.4.99"\n')

    return path


@pytest.fixture(scope='session')
def real_build():
    """Directory of a real nRF5340 DK build, if one is around.

    Everything essential is covered with synthetic ELFs; these tests add the
    real log_strings section, the real application HEX and the published
    golden build_id on top.
    """
    patterns = []
    env = os.environ.get('EXTDICT_TEST_ELF')
    if env:
        patterns.append(env)
    patterns += [
        str(MODULE_DIR / 'build*/zephyr/zephyr.elf'),
        '/workdir/build*/zephyr/zephyr.elf',
        '/tmp/claude-*/*/*/scratchpad/build*/zephyr/zephyr.elf',
    ]

    for pattern in patterns:
        for hit in sorted(glob.glob(pattern)):
            if Path(hit).is_file():
                return Path(hit).parent

    pytest.skip('no Zephyr build with a log_strings section found; build one '
                'with: west build -b nrf5340dk/nrf5340/cpuapp '
                'extdict/samples/extdict_blinky '
                '-- -DEXTRA_ZEPHYR_MODULES=/workdir/extdict')


@pytest.fixture
def real_elf(real_build):
    return real_build / 'zephyr.elf'


# --------------------------------------------------------------------------
# Header, field by field, against doc/format.md.
# --------------------------------------------------------------------------

class TestHeader:

    def test_fixed_identity_fields(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)
        hdr = header_of(image)

        assert image[0:4] == b'ZXD1' == bytes([0x5A, 0x58, 0x44, 0x31])
        assert hdr['magic'] == MAGIC
        assert hdr['version'] == FORMAT_VERSION
        assert hdr['header_len'] == HEADER_LEN
        assert len(image) >= HEADER_LEN

    def test_flags_little_endian_target(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)
        hdr = header_of(image)

        # bit0 clear: the ELF is little-endian. bit1 set: a CRC is present.
        assert hdr['flags'] & FLAG_BIG_ENDIAN == 0
        assert hdr['flags'] & FLAG_HAS_CRC == FLAG_HAS_CRC
        assert hdr['flags'] == FLAG_HAS_CRC

    def test_payload_len_and_region_count(self, tmp_path, elf_two):
        _, image = gen(tmp_path, elf_two,
                       '--section', 'log_strings', '--section', 'extra_strings')
        hdr = header_of(image)

        assert hdr['region_count'] == 2
        assert hdr['payload_len'] == sum(r['len'] for r in regions_of(image))
        assert hdr['payload_len'] == len(LOG_STRINGS) + len(b'second region payload\x00')

    def test_reserved_fields_are_zero(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)
        hdr = header_of(image)

        assert hdr['reserved0'] == b'\x00' * 3
        assert hdr['reserved1'] == b'\x00' * 8
        assert all(r['reserved'] == 0 for r in regions_of(image))

    def test_build_str_is_nul_padded(self, tmp_path, elf):
        _, image = gen(tmp_path, elf, '--build-id-str', 'v1.2.3')
        raw = header_of(image)['build_str']

        assert len(raw) == BUILD_STR_SZ
        assert raw == b'v1.2.3' + b'\x00' * (BUILD_STR_SZ - len('v1.2.3'))
        assert raw.split(b'\x00', 1)[0].decode() == 'v1.2.3'

    def test_build_str_truncates_to_23_plus_nul(self, tmp_path, elf):
        # 26 characters: the real Zephyr version string does not fit.
        _, image = gen(tmp_path, elf, '--build-id-str', GOLDEN_BUILD_STR)
        raw = header_of(image)['build_str']

        assert len(raw) == BUILD_STR_SZ
        assert raw[:BUILD_STR_SZ - 1] == GOLDEN_BUILD_STR.encode()[:BUILD_STR_SZ - 1]
        # Still NUL-terminated inside the field, so a C reader stays in bounds.
        assert raw[BUILD_STR_SZ - 1] == 0
        assert b'\x00' in raw

    def test_build_str_exactly_23_chars_fits(self, tmp_path, elf):
        text = 'x' * (BUILD_STR_SZ - 1)
        _, image = gen(tmp_path, elf, '--build-id-str', text)
        raw = header_of(image)['build_str']

        assert raw == text.encode() + b'\x00'

    def test_build_str_truncation_does_not_change_build_id(self, tmp_path, elf):
        # The hash covers the whole version string, not the truncated field.
        _, image = gen(tmp_path, elf, '--build-id-str', GOLDEN_BUILD_STR)

        assert header_of(image)['build_id'] == fnv1a64(GOLDEN_BUILD_STR.encode())

    def test_header_is_exactly_64_bytes_before_the_table(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)
        region = regions_of(image)[0]

        # The region table starts at header_len, as readers are told to assume.
        assert header_of(image)['header_len'] == HEADER_LEN
        assert region['file_off'] >= HEADER_LEN + REGION_ENTRY_SZ


# --------------------------------------------------------------------------
# Region table and payload placement.
# --------------------------------------------------------------------------

class TestRegionTable:

    def test_single_region_fields(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)
        regions = regions_of(image)

        assert len(regions) == 1
        assert regions[0]['base'] == 0x00100000
        assert regions[0]['len'] == len(LOG_STRINGS)
        assert regions[0]['reserved'] == 0

    def test_first_file_off_is_256_aligned(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)

        assert regions_of(image)[0]['file_off'] % PAYLOAD_ALIGN == 0
        assert regions_of(image)[0]['file_off'] == PAYLOAD_ALIGN

    def test_first_file_off_aligned_with_a_full_region_table(self, tmp_path):
        # 8 regions: header + table is 192 bytes, so the alignment to 256 is
        # what keeps the payload off the table.
        path = tmp_path / 'eight.elf'
        path.write_bytes(make_elf([
            sect(f's{i}', bytes([0x41 + i]) * 4, 0x1000 * (i + 1))
            for i in range(MAX_REGIONS)]))
        args = []
        for i in range(MAX_REGIONS):
            args += ['--section', f's{i}']

        _, image = gen(tmp_path, path, *args)
        regions = regions_of(image)

        assert len(regions) == MAX_REGIONS
        assert HEADER_LEN + MAX_REGIONS * REGION_ENTRY_SZ == 192
        assert regions[0]['file_off'] == PAYLOAD_ALIGN
        assert regions[0]['file_off'] % PAYLOAD_ALIGN == 0

    def test_regions_are_packed_in_table_order(self, tmp_path, elf_two):
        _, image = gen(tmp_path, elf_two,
                       '--section', 'log_strings', '--section', 'extra_strings')
        regions = regions_of(image)

        assert regions[0]['file_off'] == PAYLOAD_ALIGN
        assert regions[1]['file_off'] == regions[0]['file_off'] + regions[0]['len']

    def test_table_order_follows_the_command_line(self, tmp_path, elf_two):
        # Reversed relative to the ELF's own section order.
        _, image = gen(tmp_path, elf_two,
                       '--section', 'extra_strings', '--section', 'log_strings')
        regions = regions_of(image)

        assert regions[0]['base'] == 0x00200000
        assert regions[1]['base'] == 0x00100000
        assert image[regions[0]['file_off']:
                     regions[0]['file_off'] + regions[0]['len']] == \
            b'second region payload\x00'

    def test_regions_do_not_overlap_in_file_space(self, tmp_path, elf_two):
        _, image = gen(tmp_path, elf_two,
                       '--section', 'log_strings', '--section', 'extra_strings')
        spans = sorted((r['file_off'], r['file_off'] + r['len'])
                       for r in regions_of(image))

        for (_, end), (start, _) in zip(spans, spans[1:]):
            assert start >= end

    def test_gap_between_table_and_payload_is_zero_filled(self, tmp_path, elf):
        # Not mandated by the format (readers must ignore it), but it keeps
        # the image deterministic and free of stale stack/heap bytes.
        _, image = gen(tmp_path, elf)
        table_end = HEADER_LEN + REGION_ENTRY_SZ

        assert image[table_end:PAYLOAD_ALIGN] == b'\x00' * (PAYLOAD_ALIGN - table_end)

    def test_duplicate_section_request_collapses(self, tmp_path, elf):
        _, image = gen(tmp_path, elf,
                       '--section', 'log_strings', '--section', 'log_strings')

        assert header_of(image)['region_count'] == 1


# --------------------------------------------------------------------------
# Payload bytes and the CRC over them.
# --------------------------------------------------------------------------

class TestPayload:

    def test_payload_is_the_section_bytes_verbatim(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)
        r = regions_of(image)[0]

        assert image[r['file_off']:r['file_off'] + r['len']] == LOG_STRINGS

    def test_payload_of_a_real_section_is_byte_identical(self, tmp_path, real_elf):
        from elftools.elf.elffile import ELFFile

        with open(real_elf, 'rb') as f:
            want = next(s for s in ELFFile(f).iter_sections()
                        if s.name == 'log_strings').data()

        _, image = gen(tmp_path, real_elf)

        assert payload_of(image) == want
        assert regions_of(image)[0]['len'] == len(want)

    def test_crc32_is_zlib_crc_over_the_payload(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)

        assert header_of(image)['payload_crc32'] == zlib.crc32(LOG_STRINGS)

    def test_crc32_covers_regions_in_table_order(self, tmp_path, elf_two):
        first = b'second region payload\x00'

        _, image = gen(tmp_path, elf_two,
                       '--section', 'extra_strings', '--section', 'log_strings')

        assert header_of(image)['payload_crc32'] == zlib.crc32(first + LOG_STRINGS)
        # ...and not the other order, which is what makes "in table order"
        # a real statement here.
        assert header_of(image)['payload_crc32'] != zlib.crc32(LOG_STRINGS + first)

    def test_crc32_covers_only_region_payloads(self, tmp_path, elf):
        # Everything outside the regions - header, table, alignment gap,
        # trailing padding - is excluded by construction.
        _, image = gen(tmp_path, elf, '--pad-to', 256)

        assert header_of(image)['payload_crc32'] == zlib.crc32(payload_of(image))
        assert len(image) > sum(r['len'] for r in regions_of(image))


# --------------------------------------------------------------------------
# --pad-to.
# --------------------------------------------------------------------------

class TestPadding:

    def test_default_pad_to_is_4(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)

        assert len(image) % DEFAULT_PAD_TO == 0

    @pytest.mark.parametrize('pad_to', [2, 4, 16, 256, 512, 4096])
    def test_pads_with_ff_to_a_multiple(self, tmp_path, elf, pad_to):
        _, body = gen(tmp_path, elf, '--pad-to', 1, name='body.bin')
        _, image = gen(tmp_path, elf, '--pad-to', pad_to, name='padded.bin')

        assert len(image) % pad_to == 0
        assert len(image) - len(body) < pad_to
        assert image[:len(body)] == body
        assert set(image[len(body):]) <= {PAD_BYTE}
        assert all(b == PAD_BYTE for b in image[len(body):])

    def test_pad_to_1_disables_padding(self, tmp_path, elf):
        _, image = gen(tmp_path, elf, '--pad-to', 1)
        regions = regions_of(image)
        end = regions[-1]['file_off'] + regions[-1]['len']

        # 256 + 41 = 297, deliberately not a multiple of anything.
        assert len(image) == end
        assert len(image) % 4 != 0

    def test_padding_does_not_change_crc_or_payload_len(self, tmp_path, elf):
        # doc/format.md: "Padding changes neither payload_crc32 nor
        # payload_len, so a padded image and an unpadded one from the same
        # build are interchangeable on the device."
        images = {p: gen(tmp_path, elf, '--pad-to', p, name=f'p{p}.bin')[1]
                  for p in (1, 4, 16, 256, 4096)}
        unpadded = images[1]

        for pad_to, image in images.items():
            hdr = header_of(image)
            assert hdr['payload_crc32'] == header_of(unpadded)['payload_crc32']
            assert hdr['payload_len'] == header_of(unpadded)['payload_len']
            assert payload_of(image) == payload_of(unpadded)
            # Interchangeable: identical up to the padding, and the region
            # table still describes exactly the same bytes.
            assert image[:len(unpadded)] == unpadded
            assert regions_of(image) == regions_of(unpadded)
            assert len(image) % pad_to == 0

    def test_padded_image_is_still_valid_and_reports_padding(self, tmp_path, elf):
        path, image = gen(tmp_path, elf, '--pad-to', 4096)
        proc = run_ok('--dump', path)

        assert proc.returncode == 0
        assert 'status        : ok' in proc.stdout
        assert 'padding' in proc.stdout
        assert f'{len(image) - 297} trailing bytes' in proc.stdout

    def test_max_size_is_checked_after_padding(self, tmp_path, elf):
        # Body is 297 bytes; padded to 512 it no longer fits a 400-byte
        # partition. The check must see the padded size.
        _, body = gen(tmp_path, elf, '--pad-to', 1, name='body.bin')
        assert len(body) == 297

        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin',
                        '--pad-to', 256, '--max-size', 400)

        assert 'padding' in proc.stderr
        assert '512' in proc.stderr
        assert not (tmp_path / 'x.bin').exists()

        # Same partition, no padding: fits.
        run_ok(elf, '--out-bin', tmp_path / 'y.bin', '--pad-to', 1,
               '--max-size', 400)

    @pytest.mark.parametrize('pad_to', [0, -1, MAX_PAD_TO + 1, 1 << 30])
    def test_pad_to_out_of_range_is_rejected(self, tmp_path, elf, pad_to):
        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin',
                        '--pad-to', str(pad_to))

        assert proc.returncode == 2
        assert '--pad-to must be between 1 and' in proc.stderr

    def test_pad_to_accepts_hex(self, tmp_path, elf):
        _, image = gen(tmp_path, elf, '--pad-to', '0x100')

        assert len(image) == 512

    def test_pad_to_rejects_non_integer(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin', '--pad-to', 'huge')

        assert proc.returncode == 2
        assert 'is not an integer' in proc.stderr

    def test_hex_output_contains_the_padding(self, tmp_path, elf):
        out_hex = tmp_path / 'dict.hex'
        _, image = gen(tmp_path, elf, '--pad-to', 512,
                       '--out-hex', out_hex, '--hex-addr', 0x10000000)
        loaded = IntelHex(str(out_hex))

        assert len(image) == 512
        assert loaded.maxaddr() == 0x10000000 + len(image) - 1
        assert loaded.tobinstr(start=0x10000000, size=len(image)) == image
        assert loaded.tobinstr(start=0x10000000 + 297, size=512 - 297) == \
            bytes([PAD_BYTE]) * (512 - 297)


# --------------------------------------------------------------------------
# build_id / build_str resolution.
# --------------------------------------------------------------------------

class TestBuildId:

    def test_build_id_is_fnv1a64_of_the_version_string(self, tmp_path, elf):
        _, image = gen(tmp_path, elf, '--build-id-str', GOLDEN_BUILD_STR)

        assert header_of(image)['build_id'] == fnv1a64(GOLDEN_BUILD_STR.encode())
        # Golden value published in doc/format.md and doc/tooling.md.
        assert header_of(image)['build_id'] == GOLDEN_BUILD_ID

    def test_tool_and_reference_hash_agree(self):
        for text in (b'', b'a', b'v1.2.3', GOLDEN_BUILD_STR.encode(),
                     bytes(range(256))):
            assert extdictgen.fnv1a64(text) == fnv1a64(text)

        assert fnv1a64(b'') == FNV64_OFFSET

    def test_build_header_is_parsed(self, tmp_path, elf, version_h):
        _, image = gen(tmp_path, elf, '--build-header', version_h)

        assert header_of(image)['build_id'] == GOLDEN_BUILD_ID
        assert header_of(image)['build_str'].split(b'\x00')[0] == \
            GOLDEN_BUILD_STR.encode()[:BUILD_STR_SZ - 1]

    def test_build_id_str_overrides_build_header(self, tmp_path, elf, version_h):
        _, image = gen(tmp_path, elf,
                       '--build-header', version_h, '--build-id-str', 'override')

        assert header_of(image)['build_id'] == fnv1a64(b'override')
        assert header_of(image)['build_id'] != GOLDEN_BUILD_ID
        assert header_of(image)['build_str'].startswith(b'override\x00')

    def test_no_build_information_yields_zero(self, tmp_path, elf):
        _, image = gen(tmp_path, elf)

        assert header_of(image)['build_id'] == 0
        assert header_of(image)['build_str'] == b'\x00' * BUILD_STR_SZ

    def test_header_without_build_version_yields_zero(self, tmp_path, elf):
        header = tmp_path / 'noversion.h'
        header.write_text('#define KERNEL_VERSION_STRING "4.4.99"\n')

        out = tmp_path / 'dict.bin'
        proc = run_ok(elf, '--out-bin', out, '--build-header', header)
        image = out.read_bytes()

        assert header_of(image)['build_id'] == 0
        assert 'no BUILD_VERSION' in proc.stderr

    def test_empty_build_id_str_yields_zero(self, tmp_path, elf):
        # An empty version string is "unknown", not a hash of nothing.
        _, image = gen(tmp_path, elf, '--build-id-str', '')

        assert header_of(image)['build_id'] == 0
        assert header_of(image)['build_id'] != fnv1a64(b'')

    def test_build_version_token_is_taken_verbatim(self, tmp_path, elf):
        header = tmp_path / 'v.h'
        header.write_text('  #define   BUILD_VERSION   v9.9.9-dirty   \n')

        _, image = gen(tmp_path, elf, '--build-header', header)

        assert header_of(image)['build_id'] == fnv1a64(b'v9.9.9-dirty')

    def test_unreadable_build_header_is_an_error(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin',
                        '--build-header', tmp_path / 'nope.h')

        assert proc.returncode == 1
        assert 'cannot read build header' in proc.stderr

    def test_real_build_reproduces_the_documented_id(self, tmp_path, real_build):
        version_h = (real_build / 'include/generated/zephyr/version.h')
        if not version_h.is_file():
            pytest.skip('build has no generated version.h')

        _, image = gen(tmp_path, real_build / 'zephyr.elf',
                       '--build-header', version_h)
        text = next(line.split('BUILD_VERSION', 1)[1].strip()
                    for line in version_h.read_text().splitlines()
                    if line.strip().startswith('#define BUILD_VERSION'))

        assert header_of(image)['build_id'] == fnv1a64(text.encode())


# --------------------------------------------------------------------------
# --max-size.
# --------------------------------------------------------------------------

class TestMaxSize:

    def test_exceeding_the_partition_fails(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin', '--max-size', 100)

        assert proc.returncode == 1
        assert 'log_dict_partition' in proc.stderr
        assert not (tmp_path / 'x.bin').exists()

    def test_exact_fit_is_accepted(self, tmp_path, elf):
        _, image = gen(tmp_path, elf, name='probe.bin')

        run_ok(elf, '--out-bin', tmp_path / 'exact.bin', '--max-size', len(image))
        run_fail(elf, '--out-bin', tmp_path / 'nope.bin',
                 '--max-size', len(image) - 1)

    def test_max_size_accepts_hex(self, tmp_path, elf):
        run_ok(elf, '--out-bin', tmp_path / 'x.bin', '--max-size', '0x10000')


# --------------------------------------------------------------------------
# Intel HEX output and merging.
# --------------------------------------------------------------------------

class TestHexOutput:

    def test_hex_is_placed_at_hex_addr(self, tmp_path, elf):
        out_hex = tmp_path / 'dict.hex'
        addr = 0x10000000

        _, image = gen(tmp_path, elf, '--out-hex', out_hex, '--hex-addr', addr)
        loaded = IntelHex(str(out_hex))

        assert loaded.minaddr() == addr
        assert loaded.maxaddr() == addr + len(image) - 1
        assert loaded.tobinstr(start=addr, size=len(image)) == image

    def test_hex_addr_zero_is_honoured(self, tmp_path, elf):
        out_hex = tmp_path / 'dict.hex'

        _, image = gen(tmp_path, elf, '--out-hex', out_hex, '--hex-addr', 0)
        loaded = IntelHex(str(out_hex))

        assert loaded.minaddr() == 0
        assert loaded.tobinstr(start=0, size=len(image)) == image

    def test_merge_places_the_dictionary_beside_the_application(self, tmp_path, elf):
        app = IntelHex()
        app.frombytes(b'\xaa' * 64, offset=0x0)
        app_hex = tmp_path / 'app.hex'
        app.write_hex_file(str(app_hex))

        merged_hex = tmp_path / 'merged.hex'
        _, image = gen(tmp_path, elf, '--merge-hex', app_hex,
                       '--out-merged-hex', merged_hex, '--hex-addr', 0x10000000)
        merged = IntelHex(str(merged_hex))

        assert merged.tobinstr(start=0, size=64) == b'\xaa' * 64
        assert merged.tobinstr(start=0x10000000, size=len(image)) == image

    def test_merge_detects_an_overlap(self, tmp_path, elf):
        app = IntelHex()
        app.frombytes(b'\xaa' * 4096, offset=0x08000000)
        app_hex = tmp_path / 'app.hex'
        app.write_hex_file(str(app_hex))

        merged_hex = tmp_path / 'merged.hex'
        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin',
                        '--merge-hex', app_hex, '--out-merged-hex', merged_hex,
                        '--hex-addr', 0x08000100)

        assert proc.returncode == 1
        assert 'overlap' in proc.stderr.lower()
        assert not merged_hex.exists()

    def test_merge_into_the_real_application_hex(self, tmp_path, real_build):
        app_hex = real_build / 'zephyr.hex'
        if not app_hex.is_file():
            pytest.skip('build has no zephyr.hex')

        merged_hex = tmp_path / 'merged.hex'
        _, image = gen(tmp_path, real_build / 'zephyr.elf',
                       '--merge-hex', app_hex, '--out-merged-hex', merged_hex,
                       '--hex-addr', 0x10000000)
        merged = IntelHex(str(merged_hex))
        app = IntelHex(str(app_hex))

        assert merged.tobinstr(start=0x10000000, size=len(image)) == image
        assert merged.tobinstr(start=app.minaddr(),
                               size=app.maxaddr() - app.minaddr() + 1) == \
            app.tobinstr(start=app.minaddr(),
                         size=app.maxaddr() - app.minaddr() + 1)

    def test_overlapping_the_application_is_caught_on_the_real_hex(
            self, tmp_path, real_build):
        app_hex = real_build / 'zephyr.hex'
        if not app_hex.is_file():
            pytest.skip('build has no zephyr.hex')

        proc = run_fail(real_build / 'zephyr.elf', '--out-bin', tmp_path / 'x.bin',
                        '--merge-hex', app_hex,
                        '--out-merged-hex', tmp_path / 'merged.hex',
                        '--hex-addr', 0x1000)

        assert 'overlaps' in proc.stderr

    def test_hex_address_space_overflow(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin',
                        '--out-hex', tmp_path / 'x.hex',
                        '--hex-addr', 0xfffffff0)

        assert proc.returncode == 1
        assert 'Intel HEX address space' in proc.stderr

    def test_bad_merge_hex_input(self, tmp_path, elf):
        app_hex = tmp_path / 'app.hex'
        app_hex.write_text('this is not intel hex\n')

        proc = run_fail(elf, '--out-bin', tmp_path / 'x.bin',
                        '--merge-hex', app_hex,
                        '--out-merged-hex', tmp_path / 'm.hex',
                        '--hex-addr', 0x10000000)

        assert proc.returncode == 1
        assert 'not a valid Intel HEX file' in proc.stderr


# --------------------------------------------------------------------------
# --out-manifest, against the schema in doc/tooling.md section 3.
# --------------------------------------------------------------------------

class TestManifest:

    def read(self, path):
        with open(path) as f:
            return json.load(f)

    def test_full_schema(self, tmp_path, elf, version_h):
        out_bin = tmp_path / 'log_dict.bin'
        out_json = tmp_path / 'log_dict.json'
        out_hex = tmp_path / 'log_dict.hex'

        run_ok(elf, '--out-bin', out_bin, '--out-manifest', out_json,
               '--build-header', version_h, '--pad-to', 4,
               '--partition-device', 'mx25r6435f@0', '--partition-offset', 0,
               '--max-size', 0x10000, '--out-hex', out_hex,
               '--hex-addr', 0x10000000)

        m = self.read(out_json)
        image = out_bin.read_bytes()

        assert m['manifest_version'] == 1

        assert m['image']['file'] == 'log_dict.bin'
        assert m['image']['size'] == len(image)
        assert m['image']['body_size'] + m['image']['pad_size'] == m['image']['size']
        assert m['image']['pad_byte'] == '0xff'
        assert m['image']['sha256'] == hashlib.sha256(image).hexdigest()
        assert m['image']['magic'] == 'ZXD1'
        assert m['image']['format_version'] == FORMAT_VERSION
        assert m['image']['endianness'] == 'little'

        assert m['identity']['build_id'] == f'0x{GOLDEN_BUILD_ID:016x}'
        assert m['identity']['build_string'] == GOLDEN_BUILD_STR
        assert m['identity']['payload_crc32'] == \
            f'0x{zlib.crc32(LOG_STRINGS):08x}'

        assert m['placement']['partition_label'] == 'log_dict_partition'
        assert m['placement']['partition_device'] == 'mx25r6435f@0'
        assert m['placement']['partition_offset'] == '0x0'
        assert m['placement']['partition_size'] == '0x10000'
        assert m['placement']['absolute_address'] == '0x10000000'
        assert m['placement']['write_alignment'] == 4

        assert m['regions'] == [{'section': 'log_strings',
                                 'link_base': '0x00100000',
                                 'length': len(LOG_STRINGS)}]

    def test_manifest_types(self, tmp_path, elf):
        out_json = tmp_path / 'm.json'
        run_ok(elf, '--out-bin', tmp_path / 'd.bin', '--out-manifest', out_json)
        m = self.read(out_json)

        assert isinstance(m['manifest_version'], int)
        for key in ('size', 'body_size', 'pad_size', 'format_version'):
            assert isinstance(m['image'][key], int), key
        for key in ('file', 'pad_byte', 'sha256', 'magic', 'endianness'):
            assert isinstance(m['image'][key], str), key
        for key in ('build_id', 'build_string', 'payload_crc32'):
            assert isinstance(m['identity'][key], str), key
        assert isinstance(m['placement']['write_alignment'], int)
        assert isinstance(m['regions'], list)

    def test_optional_placement_fields_are_null(self, tmp_path, elf):
        out_json = tmp_path / 'm.json'
        run_ok(elf, '--out-bin', tmp_path / 'd.bin', '--out-manifest', out_json)
        placement = self.read(out_json)['placement']

        assert placement['partition_device'] is None
        assert placement['partition_offset'] is None
        assert placement['partition_size'] is None
        assert placement['absolute_address'] is None
        # ...but the two that always have a value keep it.
        assert placement['partition_label'] == 'log_dict_partition'
        assert placement['write_alignment'] == DEFAULT_PAD_TO

    def test_partition_offset_zero_is_not_null(self, tmp_path, elf):
        # 0 is the usual offset; a falsy-vs-None slip would erase it.
        out_json = tmp_path / 'm.json'
        run_ok(elf, '--out-bin', tmp_path / 'd.bin', '--out-manifest', out_json,
               '--partition-offset', 0)

        assert self.read(out_json)['placement']['partition_offset'] == '0x0'

    def test_pad_size_accounts_for_padding(self, tmp_path, elf):
        out_bin = tmp_path / 'd.bin'
        out_json = tmp_path / 'm.json'
        run_ok(elf, '--out-bin', out_bin, '--out-manifest', out_json,
               '--pad-to', 512)
        m = self.read(out_json)

        assert m['image']['body_size'] == 297
        assert m['image']['pad_size'] == 512 - 297
        assert m['image']['size'] == 512 == len(out_bin.read_bytes())
        assert m['placement']['write_alignment'] == 512
        assert m['image']['sha256'] == \
            hashlib.sha256(out_bin.read_bytes()).hexdigest()

    def test_crc_in_manifest_matches_the_header(self, tmp_path, elf_two):
        out_bin = tmp_path / 'd.bin'
        out_json = tmp_path / 'm.json'
        run_ok(elf_two, '--out-bin', out_bin, '--out-manifest', out_json,
               '--section', 'extra_strings', '--section', 'log_strings')
        image = out_bin.read_bytes()

        assert self.read(out_json)['identity']['payload_crc32'] == \
            f"0x{header_of(image)['payload_crc32']:08x}"

    def test_regions_report_link_geometry(self, tmp_path, elf_two):
        out_json = tmp_path / 'm.json'
        run_ok(elf_two, '--out-bin', tmp_path / 'd.bin', '--out-manifest', out_json,
               '--section', 'log_strings', '--section', 'extra_strings')

        assert self.read(out_json)['regions'] == [
            {'section': 'log_strings', 'link_base': '0x00100000',
             'length': len(LOG_STRINGS)},
            {'section': 'extra_strings', 'link_base': '0x00200000',
             'length': len(b'second region payload\x00')},
        ]

    def test_big_endian_target_is_reported(self, tmp_path):
        path = tmp_path / 'be.elf'
        path.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 0x8000)],
                                  little=False))
        out_json = tmp_path / 'm.json'
        run_ok(path, '--out-bin', tmp_path / 'd.bin', '--out-manifest', out_json)

        assert self.read(out_json)['image']['endianness'] == 'big'

    def test_ci_recipe_from_doc_tooling_section_8(self, tmp_path, elf):
        # The exact assertions doc/tooling.md tells integrators to run.
        out_bin = tmp_path / 'log_dict.bin'
        out_json = tmp_path / 'log_dict.json'
        run_ok(elf, '--out-bin', out_bin, '--out-manifest', out_json,
               '--max-size', 0x10000)

        m = self.read(out_json)
        data = (out_json.parent / m['image']['file']).read_bytes()

        assert len(data) == m['image']['size']
        assert hashlib.sha256(data).hexdigest() == m['image']['sha256']
        assert data[:4] == b'ZXD1'
        ps = m['placement']['partition_size']
        assert ps is None or len(data) <= int(ps, 16)

    def test_reader_from_doc_tooling_section_4(self, tmp_path, elf_two):
        # The standalone parser doc/tooling.md publishes must accept our image.
        out_bin = tmp_path / 'd.bin'
        run_ok(elf_two, '--out-bin', out_bin, '--build-id-str', GOLDEN_BUILD_STR,
               '--section', 'log_strings', '--section', 'extra_strings')
        image = out_bin.read_bytes()

        assert image[:4] == b'ZXD1'
        (version, header_len, flags, build_id, crc32,
         payload_len, region_count) = struct.unpack_from('<HHIQIIB', image, 4)
        assert version == 1
        endian = '>' if flags & 0x1 else '<'
        build_str = image[32:56].split(b'\0')[0].decode()

        regions, payload = [], b''
        for i in range(region_count):
            off = header_len + i * 16
            base, length, file_off, _ = struct.unpack_from(endian + 'IIII',
                                                           image, off)
            regions.append((base, length, file_off))
            payload += image[file_off:file_off + length]

        assert flags & 0x2
        assert zlib.crc32(payload) == crc32
        assert len(payload) == payload_len
        assert build_id == GOLDEN_BUILD_ID
        assert build_str == GOLDEN_BUILD_STR[:BUILD_STR_SZ - 1]
        assert [r[0] for r in regions] == [0x00100000, 0x00200000]


# --------------------------------------------------------------------------
# --dump.
# --------------------------------------------------------------------------

class TestDump:

    def test_dump_of_a_valid_image(self, tmp_path, elf):
        path, image = gen(tmp_path, elf, '--build-id-str', 'v1.2.3')
        proc = run_ok('--dump', path)

        assert 'ZXD1 v1, header_len 64' in proc.stdout
        assert 'little' in proc.stdout
        assert "build_id      : 0x%016x  'v1.2.3'" % fnv1a64(b'v1.2.3') in proc.stdout
        assert f'payload       : {len(LOG_STRINGS)} bytes' in proc.stdout
        assert 'regions       : 1' in proc.stdout
        assert '[0] base 0x00100000..0x00100029 len 41 file_off 256 (ok)' in proc.stdout
        assert proc.stdout.rstrip().endswith('status        : ok')

    def test_dump_takes_the_image_as_a_positional(self, tmp_path, elf):
        path, _ = gen(tmp_path, elf)
        proc = run_ok(path, '--dump')

        assert 'status        : ok' in proc.stdout

    def test_dump_without_an_image_is_an_error(self):
        proc = run_fail('--dump')

        assert proc.returncode == 2
        assert 'needs an image path' in proc.stderr

    def test_dump_of_a_big_endian_image(self, tmp_path):
        path = tmp_path / 'be.elf'
        path.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 0x8000)],
                                  little=False))
        out, image = gen(tmp_path, path, '--build-id-str', 'v1.2.3')

        assert header_of(image, '>')['version'] == FORMAT_VERSION
        assert header_of(image, '>')['flags'] == FLAG_BIG_ENDIAN | FLAG_HAS_CRC
        assert regions_of(image, '>')[0]['base'] == 0x8000
        # Decoding it as little-endian is nonsense, which is the point.
        assert header_of(image, '<')['version'] != FORMAT_VERSION

        proc = run_ok('--dump', out)
        assert 'endianness    : big (matches the layout)' in proc.stdout
        assert 'status        : ok' in proc.stdout

    def test_dump_rejects_bad_magic(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, OFF_MAGIC, b'XXD1'))

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1
        assert 'bad magic' in proc.stderr

    def test_dump_rejects_an_unknown_version(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, OFF_VERSION, struct.pack('<H', 2)))

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1
        assert 'version' in proc.stderr

    def test_dump_rejects_a_bad_header_len(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, OFF_HEADER_LEN, struct.pack('<H', 48)))

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1

    def test_dump_rejects_a_short_file(self, tmp_path):
        broken = tmp_path / 'short.bin'
        broken.write_bytes(MAGIC + b'\x00' * 20)

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1
        assert 'too short' in proc.stderr

    def test_dump_rejects_a_truncated_region_table(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        # Claim two regions, then cut the file inside the second entry.
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, OFF_REGION_COUNT, b'\x02')[:88])

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1
        assert 'region table runs past the end' in proc.stderr

    def test_dump_reports_a_file_off_past_eof(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, HEADER_LEN + R_FILE_OFF,
                                   struct.pack('<I', len(image) + 4096)))

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1
        assert 'TRUNCATED' in proc.stdout
        assert 'status        : INVALID' in proc.stdout

    def test_dump_reports_a_file_off_inside_the_header(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, HEADER_LEN + R_FILE_OFF,
                                   struct.pack('<I', 8)))

        proc = run_fail('--dump', broken)

        assert 'INVALID' in proc.stdout

    def test_dump_reports_a_zero_length_region(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, HEADER_LEN + R_LEN,
                                   struct.pack('<I', 0)))

        proc = run_fail('--dump', broken)

        assert 'INVALID' in proc.stdout

    def test_dump_reports_a_crc_mismatch(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        off = regions_of(image)[0]['file_off']
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, off, bytes([image[off] ^ 0xff])))

        proc = run_fail('--dump', broken)

        assert proc.returncode == 1
        assert 'crc32 mismatch' in proc.stdout
        assert 'status        : INVALID' in proc.stdout

    def test_dump_reports_a_payload_len_mismatch(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, OFF_PAYLOAD_LEN, struct.pack('<I', 7)))

        proc = run_fail('--dump', broken)

        assert 'payload_len 7' in proc.stdout
        assert 'status        : INVALID' in proc.stdout

    def test_dump_reports_too_many_regions(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        # region_count 9 exceeds the format limit; the table entries after
        # the first are zeroed padding, so they are INVALID as well.
        broken = tmp_path / 'broken.bin'
        broken.write_bytes(patched(image, OFF_REGION_COUNT,
                                   bytes([MAX_REGIONS + 1])))

        proc = run_fail('--dump', broken)

        assert 'exceeds the format limit' in proc.stdout
        assert 'status        : INVALID' in proc.stdout

    def test_dump_of_a_missing_file(self, tmp_path):
        proc = run_fail('--dump', tmp_path / 'nope.bin')

        assert proc.returncode == 1
        assert 'cannot read' in proc.stderr

    def test_dump_and_verify_are_exclusive(self, tmp_path, elf):
        path, _ = gen(tmp_path, elf)
        proc = run_fail(elf, '--dump', path, '--verify-image', path)

        assert proc.returncode == 2
        assert 'mutually exclusive' in proc.stderr


# --------------------------------------------------------------------------
# --verify-image.
# --------------------------------------------------------------------------

class TestVerifyImage:

    def test_matching_elf(self, tmp_path, elf):
        path, _ = gen(tmp_path, elf, '--build-id-str', 'v1.2.3')
        proc = run_ok(elf, '--verify-image', path, '--build-id-str', 'v1.2.3')

        assert 'structure     : ok' in proc.stdout
        assert 'byte-identical' in proc.stdout
        assert 'result        : ok' in proc.stdout

    def test_matching_real_build(self, tmp_path, real_elf):
        path, _ = gen(tmp_path, real_elf)
        proc = run_ok(real_elf, '--verify-image', path)

        assert 'result        : ok' in proc.stdout
        assert 'byte-identical' in proc.stdout

    def test_non_matching_elf(self, tmp_path, elf):
        other = tmp_path / 'other.elf'
        other.write_bytes(make_elf([
            sect('log_strings', b'completely different strings\x00', 0x00100000)]))
        path, _ = gen(tmp_path, elf)

        proc = run_fail(other, '--verify-image', path)

        assert proc.returncode == 1
        assert 'DIFFERS' in proc.stdout
        assert 'result        : MISMATCH' in proc.stdout

    def test_same_length_different_bytes(self, tmp_path, elf):
        other = tmp_path / 'other.elf'
        payload = bytearray(LOG_STRINGS)
        payload[10] ^= 0x20
        other.write_bytes(make_elf([sect('log_strings', bytes(payload),
                                         0x00100000)]))
        path, _ = gen(tmp_path, elf)

        proc = run_fail(other, '--verify-image', path)

        assert 'first difference at payload offset 10' in proc.stdout
        assert 'result        : MISMATCH' in proc.stdout

    def test_relocated_section_is_a_mismatch(self, tmp_path, elf):
        other = tmp_path / 'other.elf'
        other.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 0x00200000)]))
        path, _ = gen(tmp_path, elf)

        proc = run_fail(other, '--verify-image', path)

        assert 'MISMATCH' in proc.stdout

    def test_build_id_mismatch(self, tmp_path, elf):
        path, _ = gen(tmp_path, elf, '--build-id-str', 'v1.2.3')
        proc = run_fail(elf, '--verify-image', path, '--build-id-str', 'v9.9.9')

        assert proc.returncode == 1
        assert 'build_id' in proc.stdout
        assert 'MISMATCH' in proc.stdout

    def test_build_id_not_checked_without_build_information(self, tmp_path, elf):
        path, _ = gen(tmp_path, elf, '--build-id-str', 'v1.2.3')
        proc = run_ok(elf, '--verify-image', path)

        assert 'not checked' in proc.stdout
        assert 'result        : ok' in proc.stdout

    def test_padding_does_not_fail_verification(self, tmp_path, elf):
        path, image = gen(tmp_path, elf, '--pad-to', 4096)
        proc = run_ok(elf, '--verify-image', path)

        assert 'trailing bytes' in proc.stdout
        assert 'result        : ok' in proc.stdout

    def test_region_count_mismatch(self, tmp_path, elf, elf_two):
        path, _ = gen(tmp_path, elf)
        proc = run_fail(elf_two, '--verify-image', path,
                        '--section', 'log_strings', '--section', 'extra_strings')

        assert 'MISSING from the image' in proc.stdout
        assert 'result        : MISMATCH' in proc.stdout

    def test_corrupt_image_fails_verification(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)
        off = regions_of(image)[0]['file_off']
        path.write_bytes(patched(image, off, bytes([image[off] ^ 0xff])))

        proc = run_fail(elf, '--verify-image', path)

        assert 'structure     : INVALID' in proc.stdout
        assert 'result        : MISMATCH' in proc.stdout

    def test_verify_requires_an_elf(self, tmp_path, elf):
        path, _ = gen(tmp_path, elf)
        proc = run_fail('--verify-image', path)

        assert proc.returncode == 2
        assert 'needs the ELF binary' in proc.stderr


# --------------------------------------------------------------------------
# --allow-empty.
# --------------------------------------------------------------------------

class TestAllowEmpty:

    def test_missing_section_yields_a_valid_zero_region_image(self, tmp_path, elf):
        # NOTE: doc/format.md's header table says region_count is "1..8",
        # but a zero-region image is what --allow-empty is documented to
        # produce, what --dump calls valid, and what the device explicitly
        # accepts (src/log_extdict_core.c:348). Two implementations against
        # one line of prose: the prose is the thing that is wrong, so this
        # asserts the behaviour, not the table.
        out = tmp_path / 'empty.bin'
        proc = run_ok(elf, '--out-bin', out, '--section', 'nosuch',
                      '--allow-empty')
        image = out.read_bytes()
        hdr = header_of(image)

        assert 'not found' in proc.stderr
        assert len(image) == HEADER_LEN
        assert hdr['magic'] == MAGIC
        assert hdr['version'] == FORMAT_VERSION
        assert hdr['region_count'] == 0
        assert hdr['payload_len'] == 0
        assert hdr['payload_crc32'] == zlib.crc32(b'')
        assert hdr['flags'] & FLAG_HAS_CRC

        assert run_ok('--dump', out).stdout.count('status        : ok') == 1

    def test_empty_section_is_skipped(self, tmp_path):
        path = tmp_path / 'empty_sect.elf'
        path.write_bytes(make_elf([sect('log_strings', b'', 0x00100000)]))
        out = tmp_path / 'd.bin'

        proc = run_ok(path, '--out-bin', out, '--allow-empty')

        assert 'empty' in proc.stderr
        assert header_of(out.read_bytes())['region_count'] == 0

    def test_one_missing_one_present(self, tmp_path, elf):
        out = tmp_path / 'd.bin'
        run_ok(elf, '--out-bin', out, '--section', 'nosuch',
               '--section', 'log_strings', '--allow-empty')
        image = out.read_bytes()

        assert header_of(image)['region_count'] == 1
        assert payload_of(image) == LOG_STRINGS

    def test_manifest_of_an_empty_image(self, tmp_path, elf):
        out_json = tmp_path / 'm.json'
        run_ok(elf, '--out-bin', tmp_path / 'd.bin', '--section', 'nosuch',
               '--allow-empty', '--out-manifest', out_json)
        with open(out_json) as f:
            m = json.load(f)

        assert m['regions'] == []
        assert m['identity']['payload_crc32'] == '0x00000000'
        assert m['image']['size'] == HEADER_LEN

    def test_without_allow_empty_it_is_an_error(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin',
                        '--section', 'nosuch')

        assert proc.returncode == 1
        assert "section 'nosuch' not found" in proc.stderr


# --------------------------------------------------------------------------
# Determinism.
# --------------------------------------------------------------------------

class TestDeterminism:

    def test_two_runs_are_byte_identical(self, tmp_path, elf_two):
        args = ('--build-id-str', GOLDEN_BUILD_STR,
                '--section', 'log_strings', '--section', 'extra_strings',
                '--pad-to', 256)
        _, first = gen(tmp_path, elf_two, *args, name='a.bin')
        _, second = gen(tmp_path, elf_two, *args, name='b.bin')

        assert first == second
        assert hashlib.sha256(first).hexdigest() == \
            hashlib.sha256(second).hexdigest()

    def test_two_runs_on_the_real_elf_are_byte_identical(self, tmp_path, real_elf):
        _, first = gen(tmp_path, real_elf, name='a.bin')
        _, second = gen(tmp_path, real_elf, name='b.bin')

        assert first == second

    def test_manifest_is_deterministic(self, tmp_path, elf):
        first = tmp_path / 'a.json'
        second = tmp_path / 'b.json'
        run_ok(elf, '--out-bin', tmp_path / 'log_dict.bin',
               '--out-manifest', first, '--build-id-str', 'v1')
        run_ok(elf, '--out-bin', tmp_path / 'log_dict.bin',
               '--out-manifest', second, '--build-id-str', 'v1')

        assert first.read_bytes() == second.read_bytes()

    def test_output_does_not_depend_on_the_output_path(self, tmp_path, elf):
        _, first = gen(tmp_path, elf, name='one.bin')
        _, second = gen(tmp_path, elf, name='two/three.bin')

        assert first == second


# --------------------------------------------------------------------------
# Error paths: every one exits nonzero and says something usable.
# --------------------------------------------------------------------------

class TestErrors:

    def test_missing_section(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin',
                        '--section', 'log_stringz')

        assert proc.returncode == 1
        assert "section 'log_stringz' not found" in proc.stderr
        assert 'LOG_FMT_SECTION' in proc.stderr

    def test_nonexistent_elf(self, tmp_path):
        proc = run_fail(tmp_path / 'nope.elf', '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1
        assert 'cannot read ELF' in proc.stderr

    def test_unreadable_elf(self, tmp_path, elf):
        elf.chmod(0o000)
        try:
            proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin')
        finally:
            elf.chmod(0o644)

        assert proc.returncode == 1
        assert 'cannot read ELF' in proc.stderr
        assert 'Permission denied' in proc.stderr

    def test_not_an_elf(self, tmp_path):
        junk = tmp_path / 'junk.elf'
        junk.write_bytes(b'#!/bin/sh\necho not an elf\n')

        proc = run_fail(junk, '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1
        assert 'not a valid ELF file' in proc.stderr

    def test_truncated_elf(self, tmp_path, elf):
        truncated = tmp_path / 'cut.elf'
        truncated.write_bytes(elf.read_bytes()[:40])

        proc = run_fail(truncated, '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1

    def test_nobits_section(self, tmp_path):
        path = tmp_path / 'nobits.elf'
        path.write_bytes(make_elf([sect('log_strings', b'\x00' * 32, 0x1000,
                                        sh_type=SHT_NOBITS)]))

        proc = run_fail(path, '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1
        assert 'SHT_NOBITS' in proc.stderr

    def test_duplicate_section_names_in_the_elf(self, tmp_path):
        path = tmp_path / 'dup.elf'
        path.write_bytes(make_elf([sect('log_strings', b'a' * 8, 0x1000),
                                   sect('log_strings', b'b' * 8, 0x2000)]))

        proc = run_fail(path, '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1
        assert "2 sections named 'log_strings'" in proc.stderr

    def test_too_many_regions(self, tmp_path):
        count = MAX_REGIONS + 1
        path = tmp_path / 'many.elf'
        path.write_bytes(make_elf([sect(f's{i}', b'x' * 4, 0x1000 * (i + 1))
                                   for i in range(count)]))
        args = []
        for i in range(count):
            args += ['--section', f's{i}']

        proc = run_fail(path, '--out-bin', tmp_path / 'd.bin', *args)

        assert proc.returncode == 1
        assert f'the format allows {MAX_REGIONS}' in proc.stderr

    def test_overlapping_sections(self, tmp_path):
        path = tmp_path / 'ovl.elf'
        path.write_bytes(make_elf([sect('a', b'x' * 16, 0x1000),
                                   sect('b', b'y' * 16, 0x1008)]))

        proc = run_fail(path, '--out-bin', tmp_path / 'd.bin',
                        '--section', 'a', '--section', 'b')

        assert proc.returncode == 1
        assert 'overlap' in proc.stderr

    def test_section_outside_the_32_bit_region_fields(self, tmp_path):
        path = tmp_path / 'high.elf'
        path.write_bytes(make_elf([sect('log_strings', b'x' * 32, 0xfffffff0)]))

        proc = run_fail(path, '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1
        assert '32-bit region fields' in proc.stderr

    def test_section_at_address_zero_warns_but_succeeds(self, tmp_path):
        path = tmp_path / 'zero.elf'
        path.write_bytes(make_elf([sect('log_strings', b'x' * 32, 0)]))
        out = tmp_path / 'd.bin'

        proc = run_ok(path, '--out-bin', out)

        assert 'address 0' in proc.stderr
        assert regions_of(out.read_bytes())[0]['base'] == 0

    def test_unwritable_output_path(self, tmp_path, elf):
        blocker = tmp_path / 'blocker'
        blocker.write_text('a regular file, not a directory\n')

        proc = run_fail(elf, '--out-bin', blocker / 'sub' / 'd.bin')

        assert proc.returncode == 1
        assert 'cannot write' in proc.stderr

    def test_out_bin_is_required(self, tmp_path, elf):
        proc = run_fail(elf)

        assert proc.returncode == 2
        assert '--out-bin is required' in proc.stderr

    def test_elf_is_required(self, tmp_path):
        proc = run_fail('--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 2
        assert 'ELF binary is required' in proc.stderr

    def test_out_hex_requires_hex_addr(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin',
                        '--out-hex', tmp_path / 'd.hex')

        assert proc.returncode == 2
        assert '--out-hex requires --hex-addr' in proc.stderr

    def test_hex_addr_requires_an_output(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin',
                        '--hex-addr', 0x10000000)

        assert proc.returncode == 2
        assert '--hex-addr requires' in proc.stderr

    def test_merge_hex_needs_out_merged_hex(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin',
                        '--merge-hex', tmp_path / 'app.hex',
                        '--hex-addr', 0x10000000)

        assert proc.returncode == 2
        assert 'must be used together' in proc.stderr

    def test_out_merged_hex_needs_merge_hex(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin',
                        '--out-merged-hex', tmp_path / 'm.hex')

        assert proc.returncode == 2
        assert 'must be used together' in proc.stderr

    def test_unknown_option(self, tmp_path, elf):
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin', '--nonsense')

        assert proc.returncode == 2

    def test_options_are_not_abbreviated(self, tmp_path, elf):
        # allow_abbrev=False: '--pad' must not silently mean '--pad-to'.
        proc = run_fail(elf, '--out-bin', tmp_path / 'd.bin', '--pad', '4')

        assert proc.returncode == 2

    def test_a_failed_run_writes_nothing(self, tmp_path, elf):
        out = tmp_path / 'd.bin'
        run_fail(elf, '--out-bin', out, '--section', 'nosuch')

        assert not out.exists()


# --------------------------------------------------------------------------
# The module as a library, and the CLI end to end.
# --------------------------------------------------------------------------

class TestModuleApi:

    def test_constants_match_the_documented_format(self):
        assert extdictgen.MAGIC == MAGIC
        assert extdictgen.VERSION == FORMAT_VERSION
        assert extdictgen.HEADER_LEN == HEADER_LEN
        assert extdictgen.BUILD_STR_SZ == BUILD_STR_SZ
        assert extdictgen.REGION_ENTRY_SZ == REGION_ENTRY_SZ
        assert extdictgen.MAX_REGIONS == MAX_REGIONS
        assert extdictgen.PAYLOAD_ALIGN == PAYLOAD_ALIGN
        assert extdictgen.FLAG_BIG_ENDIAN == FLAG_BIG_ENDIAN
        assert extdictgen.FLAG_HAS_CRC == FLAG_HAS_CRC
        assert extdictgen.FNV64_OFFSET == FNV64_OFFSET
        assert extdictgen.FNV64_PRIME == FNV64_PRIME
        assert extdictgen.PAD_BYTE == bytes([PAD_BYTE])
        assert extdictgen.DEFAULT_PAD_TO == DEFAULT_PAD_TO
        assert extdictgen.MAX_PAD_TO == MAX_PAD_TO

    def test_main_returns_zero(self, tmp_path, elf):
        out = tmp_path / 'd.bin'

        assert extdictgen.main([str(elf), '--out-bin', str(out)]) == 0
        assert out.read_bytes()[:4] == MAGIC

    def test_main_raises_gen_error(self, tmp_path, elf):
        with pytest.raises(extdictgen.GenError):
            extdictgen.main([str(elf), '--out-bin', str(tmp_path / 'd.bin'),
                             '--section', 'nosuch'])

    def test_main_dump_returns_the_exit_code(self, tmp_path, elf):
        path, image = gen(tmp_path, elf)

        assert extdictgen.main(['--dump', str(path)]) == 0

        broken = tmp_path / 'broken.bin'
        off = regions_of(image)[0]['file_off']
        broken.write_bytes(patched(image, off, bytes([image[off] ^ 0xff])))

        assert extdictgen.main(['--dump', str(broken)]) == 1

    def test_pad_image_is_a_pure_append(self):
        body = b'\x01\x02\x03'

        assert extdictgen.pad_image(body, 1) == body
        assert extdictgen.pad_image(body, 4) == body + b'\xff'
        assert extdictgen.pad_image(body, 256) == body + b'\xff' * 253
        assert extdictgen.pad_image(b'\x00' * 256, 256) == b'\x00' * 256

    def test_encode_and_decode_build_str(self):
        assert extdictgen.encode_build_str('v1') == b'v1'
        assert len(extdictgen.encode_build_str('x' * 100)) == BUILD_STR_SZ - 1
        assert extdictgen.decode_build_str(b'v1\x00\x00') == 'v1'
        assert extdictgen.decode_build_str(b'\x00' * BUILD_STR_SZ) == ''

    def test_parse_image_round_trip(self, tmp_path, elf_two):
        _, image = gen(tmp_path, elf_two,
                       '--section', 'log_strings', '--section', 'extra_strings',
                       '--build-id-str', 'v1.2.3', '--pad-to', 4096)
        info = extdictgen.parse_image(image)

        assert info.ok
        assert info.version == FORMAT_VERSION
        assert info.build_id == fnv1a64(b'v1.2.3')
        assert info.build_str == 'v1.2.3'
        assert info.region_count == 2
        assert info.payload == LOG_STRINGS + b'second region payload\x00'
        assert info.trailing == 4096 - 297 - len(b'second region payload\x00')
        assert not info.big_endian

    def test_cli_end_to_end(self, tmp_path, real_build):
        """One invocation with the full set of build-system options."""
        elf = real_build / 'zephyr.elf'
        version_h = real_build / 'include/generated/zephyr/version.h'
        if not version_h.is_file():
            pytest.skip('build has no generated version.h')

        out = tmp_path / 'out'
        proc = run_ok(elf,
                      '--out-bin', out / 'log_dict.bin',
                      '--out-hex', out / 'log_dict.hex',
                      '--out-manifest', out / 'log_dict.json',
                      '--build-header', version_h,
                      '--section', 'log_strings',
                      '--hex-addr', 0x10000000,
                      '--partition-device', 'mx25r6435f@0',
                      '--partition-offset', 0,
                      '--max-size', 0x10000,
                      '--pad-to', 4,
                      '-v')

        image = (out / 'log_dict.bin').read_bytes()
        with open(out / 'log_dict.json') as f:
            manifest = json.load(f)

        assert 'log_strings' in proc.stdout
        assert f'{len(image)} B image' in proc.stdout
        assert 'INFO' in proc.stderr

        assert image[:4] == MAGIC
        assert manifest['image']['sha256'] == hashlib.sha256(image).hexdigest()
        assert manifest['image']['size'] == len(image) <= 0x10000
        assert IntelHex(str(out / 'log_dict.hex')).tobinstr(
            start=0x10000000, size=len(image)) == image

        # And the two read-only modes agree with what was just produced.
        assert run_ok('--dump', out / 'log_dict.bin').stdout.count(
            'status        : ok') == 1
        assert 'result        : ok' in run_ok(
            elf, '--verify-image', out / 'log_dict.bin',
            '--build-header', version_h).stdout

    def test_cli_matches_the_cmake_invocation(self, tmp_path, real_build):
        """The exact argument set CMakeLists.txt assembles for a flash-map
        build with LOG_EXTDICT_GEN_HEX and LOG_EXTDICT_GEN_MERGED_HEX on.

        Kept in step with the list built at CMakeLists.txt:124-177; if an
        option is renamed there and not here, the shipped build integration
        is what breaks, not this test.
        """
        elf = real_build / 'zephyr.elf'
        version_h = real_build / 'include/generated/zephyr/version.h'
        app_hex = real_build / 'zephyr.hex'
        if not version_h.is_file() or not app_hex.is_file():
            pytest.skip('build has no generated version.h / zephyr.hex')

        out = tmp_path / 'zephyr'
        run_ok(elf,
               '--out-bin', out / 'log_dict.bin',
               '--out-manifest', out / 'log_dict.json',
               '--build-header', version_h,
               '--allow-empty',
               '--partition-offset', 0x0,
               '--max-size', 0x10000,
               '--partition-device', 'mx25r6435f@0',
               '--out-hex', out / 'log_dict.hex',
               '--hex-addr', 0x10000000,
               '--merge-hex', app_hex,
               '--out-merged-hex', out / 'extdict_merged.hex')

        for name in ('log_dict.bin', 'log_dict.json', 'log_dict.hex',
                     'extdict_merged.hex'):
            assert (out / name).is_file(), name

        image = (out / 'log_dict.bin').read_bytes()
        with open(out / 'log_dict.json') as f:
            manifest = json.load(f)

        assert manifest['placement'] == {
            'partition_label': 'log_dict_partition',
            'partition_device': 'mx25r6435f@0',
            'partition_offset': '0x0',
            'partition_size': '0x10000',
            'absolute_address': '0x10000000',
            'write_alignment': DEFAULT_PAD_TO,
        }
        assert len(image) <= 0x10000
        assert IntelHex(str(out / 'extdict_merged.hex')).tobinstr(
            start=0x10000000, size=len(image)) == image


# --------------------------------------------------------------------------
# ELF variants. The strip targets are 32-bit, but the generator also runs on
# builds where it is inactive - native_sim is x86-64 - and on big-endian
# targets, where the whole image changes byte order.
# --------------------------------------------------------------------------

class TestElfVariants:

    def test_elf64_little_endian(self, tmp_path):
        path = tmp_path / 'x64.elf'
        path.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 0x00100000)],
                                  elfclass=64, machine=EM_X86_64))

        _, image = gen(tmp_path, path)

        assert header_of(image)['flags'] & FLAG_BIG_ENDIAN == 0
        assert regions_of(image)[0]['base'] == 0x00100000
        assert payload_of(image) == LOG_STRINGS

    def test_elf64_big_endian(self, tmp_path):
        path = tmp_path / 'be64.elf'
        path.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 0x00100000)],
                                  elfclass=64, little=False, machine=21))
        out, image = gen(tmp_path, path, '--build-id-str', 'v1')

        assert header_of(image, '>')['flags'] == FLAG_BIG_ENDIAN | FLAG_HAS_CRC
        assert header_of(image, '>')['payload_crc32'] == zlib.crc32(LOG_STRINGS)
        assert regions_of(image, '>')[0]['base'] == 0x00100000
        assert 'endianness    : big' in run_ok('--dump', out).stdout

    def test_elf64_section_above_4_gib_is_rejected(self, tmp_path):
        # A 64-bit link can put the section where the 32-bit region fields
        # cannot describe it; that has to be an error, not a truncation.
        path = tmp_path / 'high64.elf'
        path.write_bytes(make_elf([sect('log_strings', LOG_STRINGS, 1 << 32)],
                                  elfclass=64, machine=EM_X86_64))

        proc = run_fail(path, '--out-bin', tmp_path / 'd.bin')

        assert proc.returncode == 1
        assert '32-bit region fields' in proc.stderr

    def test_elf64_without_the_section(self, tmp_path):
        # The native_sim shape: no LINKER_DEVNULL_SUPPORT, so the linker
        # never emits log_strings and the build ships an empty image while
        # the device reads its strings from memory. CMakeLists.txt passes
        # --allow-empty on every build for exactly this reason.
        path = tmp_path / 'nostrip.elf'
        path.write_bytes(make_elf([sect('rodata', b'not the strings\x00', 0x1000)],
                                  elfclass=64, machine=EM_X86_64))
        out = tmp_path / 'log_dict.bin'

        run_ok(path, '--out-bin', out, '--allow-empty')
        image = out.read_bytes()

        assert len(image) == HEADER_LEN
        assert header_of(image)['region_count'] == 0
        assert run_ok('--dump', out).returncode == 0

    def test_a_real_host_elf_is_handled(self, tmp_path):
        # Any ELF64 the container has; proves nothing about extdict, but it
        # is a free check that the reader path is not tied to our synthesizer.
        host_elf = Path(sys.executable).resolve()
        out = tmp_path / 'd.bin'

        run_ok(host_elf, '--out-bin', out, '--allow-empty')

        assert out.read_bytes()[:4] == MAGIC


# --------------------------------------------------------------------------
# The top of the 32-bit address space, where the writer and the readers
# disagree. See the xfail below.
# --------------------------------------------------------------------------

class TestAddressBoundary:

    def test_region_ending_on_the_last_byte_is_accepted(self, tmp_path):
        path = tmp_path / 'near.elf'
        path.write_bytes(make_elf([sect('log_strings', b'x' * 0xfff, 0xfffff000)]))

        _, image = gen(tmp_path, path)
        region = regions_of(image)[0]

        assert region['base'] + region['len'] == 0xffffffff

    def test_dump_accepts_a_region_ending_exactly_at_4_gib(self, tmp_path):
        # base + len == 2**32: every address in the region still fits a
        # uint32. Both readers accept it - parse_image() faults a region
        # only when base + len is *greater* than 2**32, and the device does
        # the same (src/log_extdict_core.c:380). Documented here because the
        # generator disagrees; see the xfail below.
        path = tmp_path / 'top.bin'
        path.write_bytes(make_image([(0xfffff000, b'x' * 0x1000)]))

        proc = run_ok('--dump', path)

        assert '[0] base 0xfffff000..0x100000000 len 4096' in proc.stdout
        assert 'status        : ok' in proc.stdout

    # Regression: the writer used to reject base + len == 2**32 while both
    # readers accept it (parse_image() and log_extdict_core.c:380 fault only
    # on > 2**32). base and len live in separate uint32 fields and the sum is
    # never stored, so the geometry is legal and must round-trip.
    def test_generator_accepts_a_region_ending_exactly_at_4_gib(self, tmp_path):
        path = tmp_path / 'top.elf'
        path.write_bytes(make_elf([sect('log_strings', b'x' * 0x1000, 0xfffff000)]))

        out, image = gen(tmp_path, path)
        region = regions_of(image)[0]

        assert region['base'] + region['len'] == 1 << 32
        assert run_ok('--dump', out).returncode == 0


# --------------------------------------------------------------------------
# Images built without the generator, per doc/tooling.md section 7. The
# reader has to accept anything the format permits, not only its own output.
# --------------------------------------------------------------------------

class TestThirdPartyImages:

    def test_hand_built_image_is_valid(self, tmp_path):
        path = tmp_path / 'hand.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS)],
                                    build_id=GOLDEN_BUILD_ID,
                                    build_str=GOLDEN_BUILD_STR.encode()))

        proc = run_ok('--dump', path)

        assert 'status        : ok' in proc.stdout
        assert f'0x{GOLDEN_BUILD_ID:016x}' in proc.stdout

    def test_hand_built_image_verifies_against_the_elf(self, tmp_path, elf):
        # The whole promise of section 7: wrap the section bytes and the
        # linker geometry in the documented header and the tooling accepts it.
        path = tmp_path / 'hand.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS)],
                                    build_id=GOLDEN_BUILD_ID,
                                    build_str=GOLDEN_BUILD_STR.encode()))

        proc = run_ok(elf, '--verify-image', path,
                      '--build-id-str', GOLDEN_BUILD_STR)

        assert 'byte-identical' in proc.stdout
        assert 'result        : ok' in proc.stdout

    def test_hand_built_image_matches_the_generator_byte_for_byte(self, tmp_path, elf):
        # Same inputs, same bytes: the format spec is complete enough to
        # reproduce the generator's output without it.
        _, produced = gen(tmp_path, elf, '--build-id-str', GOLDEN_BUILD_STR,
                          '--pad-to', 1)
        hand = make_image([(0x00100000, LOG_STRINGS)],
                          build_id=GOLDEN_BUILD_ID,
                          build_str=GOLDEN_BUILD_STR.encode())

        assert hand == produced

    def test_unaligned_first_file_off_is_tolerated(self, tmp_path, elf):
        # 256-byte alignment is a generator choice, not a reader requirement:
        # the format only says file_off must be past the header.
        path = tmp_path / 'tight.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS)],
                                    first_off=HEADER_LEN + REGION_ENTRY_SZ))

        proc = run_ok('--dump', path)

        assert 'file_off 80 (ok)' in proc.stdout
        assert 'status        : ok' in proc.stdout
        assert run_ok(elf, '--verify-image', path).returncode == 0

    def test_trailing_bytes_are_padding_not_corruption(self, tmp_path, elf):
        # doc/format.md, "Padding": a reader takes every size from
        # payload_len and the region lens, never from the file size.
        path = tmp_path / 'trailing.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS)],
                                    trailing=b'\xff' * 1000 + b'junk'))

        proc = run_ok('--dump', path)

        assert '1004 trailing bytes' in proc.stdout
        assert 'status        : ok' in proc.stdout
        assert run_ok(elf, '--verify-image', path).returncode == 0

    def test_crc_flag_clear_skips_the_crc_check(self, tmp_path):
        # bit1 clear means payload_crc32 is not valid; a reader must then
        # ignore the field rather than fault on it.
        path = tmp_path / 'nocrc.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS)],
                                    flags=0, crc=0xdeadbeef))

        proc = run_ok('--dump', path)

        assert 'crc32 0xdeadbeef (not valid)' in proc.stdout
        assert 'status        : ok' in proc.stdout

    def test_multi_region_hand_built_image(self, tmp_path, elf_two):
        second = b'second region payload\x00'
        path = tmp_path / 'hand2.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS),
                                     (0x00200000, second)]))

        assert run_ok('--dump', path).stdout.count('(ok)') == 2

        proc = run_ok(elf_two, '--verify-image', path,
                      '--section', 'log_strings', '--section', 'extra_strings')

        assert 'result        : ok' in proc.stdout

    def test_endianness_flag_disagreeing_with_the_layout_is_invalid(self, tmp_path):
        # Little-endian layout, but flags claim a big-endian target.
        path = tmp_path / 'liar.bin'
        path.write_bytes(make_image([(0x00100000, LOG_STRINGS)],
                                    flags=FLAG_HAS_CRC | FLAG_BIG_ENDIAN))

        proc = run_fail('--dump', path)

        assert 'MISMATCHES the layout' in proc.stdout
        assert 'status        : INVALID' in proc.stdout
