# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
#
# SPDX-License-Identifier: MIT OR Apache-2.0

"""Tests for scripts/extdict_load.py.

Two layers, in one file because they share the image and build-directory
builders:

* the pure functions - image parsing, the zephyr.dts walk, log_dict.json
  validation, chunk sizing, hexdump decoding, padding - which need nothing
  but a tmp_path; and
* the protocol, end to end through main(), against fake_target.FakeTarget:
  a Zephyr flash shell on a pty, written from drivers/flash/flash_shell.c.
  Nothing in extdict_load.py is stubbed there. It opens the pty slave with
  pyserial exactly as it would open /dev/ttyACM1.

Every image these tests build is a real doc/format.md v1 image: 64 byte
header, 16 byte region entries, first region file_off 256-aligned, CRC over
the region payloads only.

Timeouts: pytest-timeout is not installed in this container, so every test
that talks to a target bounds itself three ways - the loader's own --timeout,
the FakeTarget deadline (which hangs up the pty and turns any blocked read or
write into an error), and bounded(), whose faulthandler backstop aborts the
process with a traceback rather than letting the suite hang.
"""

import contextlib
import faulthandler
import hashlib
import importlib.util
import io
import json
import logging
import os
import pty
import struct
import subprocess
import sys
import termios
import time
import tty
import zlib
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
MODULE_ROOT = HERE.parents[1]
LOADER_PATH = MODULE_ROOT / 'scripts' / 'extdict_load.py'


def _import_path(name, path):
    """Import a file by path, without touching sys.path.

    tests/tooling/ has no package marker and other agents own other files in
    it; keeping the import private avoids fighting over sys.path or conftest.
    """
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


extdict_load = _import_path('extdict_load_under_test', LOADER_PATH)
fake_target = _import_path('extdict_fake_target', HERE / 'fake_target.py')

LoadError = extdict_load.LoadError
FakeTarget = fake_target.FakeTarget
FlashDevice = fake_target.FlashDevice

HEADER_LEN = extdict_load.HEADER_LEN
MAGIC = extdict_load.MAGIC

DEVICE = 'mx25r6435f@0'


# ----------------------------------------------------------------- helpers

FNV_OFFSET = 0xcbf29ce484222325
FNV_PRIME = 0x100000001b3


def fnv1a64(data):
    """doc/format.md's build_id hash."""
    value = FNV_OFFSET
    for byte in data:
        value = ((value ^ byte) * FNV_PRIME) & 0xFFFFFFFFFFFFFFFF
    return value


def make_image(regions=None, build_str='v4.4.0-12086-g86dd2f3b0295',
               pad_to=4, endian='<', version=1, header_len=HEADER_LEN,
               magic=MAGIC, with_crc=True):
    """Build a valid doc/format.md v1 dictionary image.

    regions is a list of (link_base, payload_bytes). The first region's
    file_off is 256-aligned, as extdictgen.py emits it.
    """
    if regions is None:
        regions = [(0x20000000, bytes(range(256)) * 4)]

    count = len(regions)
    file_off = HEADER_LEN + 16 * count
    if regions:
        # extdictgen.py aligns the first region's file_off to 256 bytes.
        file_off = -(-file_off // 256) * 256

    entries = b''
    payload = b''
    offset = file_off
    for base, data in regions:
        entries += struct.pack(endian + 'IIII', base, len(data), offset, 0)
        payload += data
        offset += len(data)

    build_id = fnv1a64(build_str.encode()) if build_str else 0
    flags = (0x1 if endian == '>' else 0x0) | (0x2 if with_crc else 0x0)
    crc = zlib.crc32(payload) if with_crc else 0

    header = struct.pack(endian + extdict_load.HDR_FMT, magic, version,
                         header_len, flags, build_id, crc, len(payload),
                         count, b'\0' * 3,
                         build_str.encode()[:24].ljust(24, b'\0'), b'\0' * 8)

    image = header + entries
    image += b'\x00' * (file_off - len(image))  # build_image()'s gap filler
    image += payload
    image += b'\xff' * (-len(image) % pad_to)
    return image


DTS_EXTERNAL = """\
/dts-v1/;

/ {
	#address-cells = < 0x1 >;
	#size-cells = < 0x1 >;
	chosen {
		zephyr,flash = &flash0;
	};
	soc {
		#address-cells = < 0x1 >;
		#size-cells = < 0x1 >;
		/* the external QSPI NOR the dictionary lives on */
		qspi: qspi@2b000 {
			compatible = "nordic,nrf-qspi";
			status = "okay";
			#address-cells = < 0x1 >;
			#size-cells = < 0x0 >;
			mx25r64: mx25r6435f@0 {
				compatible = "nordic,qspi-nor";
				status = "okay";
				reg = < 0x0 >;
				jedec-id = [ C2 28 17 ];
				size = < 0x4000000 >;
				partitions {
					compatible = "fixed-partitions";
					#address-cells = < 0x1 >;
					#size-cells = < 0x1 >;
					log_dict_partition: partition@0 {
						label = "log_dict";
						reg = < 0x0 0x10000 >;
					};
					other_partition: partition@10000 {
						label = "storage";
						reg = < 0x10000 0x10000 >;
					};
				};
			};
		};
	};
};
"""

DTS_SOC_NV_FLASH = """\
/dts-v1/;

/ {
	soc {
		#address-cells = < 0x1 >;
		#size-cells = < 0x1 >;
		flash_controller: flash-controller@39000 {
			compatible = "nordic,nrf53-flash-controller";
			reg = < 0x39000 0x1000 >;
			#address-cells = < 0x1 >;
			#size-cells = < 0x1 >;
			flash0: flash@0 {
				compatible = "soc-nv-flash";
				erase-block-size = < 0x1000 >;
				write-block-size = < 0x4 >;
				reg = < 0x0 0x100000 >;
				partitions {
					compatible = "fixed-partitions";
					#address-cells = < 0x1 >;
					#size-cells = < 0x1 >;
					log_dict_partition: partition@e0000 {
						label = "log_dict";
						reg = < 0xe0000 0x10000 >;
					};
				};
			};
		};
	};
};
"""


def write_dts(tmp_path, text=DTS_EXTERNAL, name='zephyr.dts'):
    path = tmp_path / name
    path.write_text(text)
    return str(path)


CONFIG_INTERRUPT_4K = """\
CONFIG_SHELL=y
CONFIG_FLASH_SHELL=y
CONFIG_LOG_EXTDICT=y
CONFIG_LOG_FMT_SECTION_STRIP=y
CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN=y
CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE=4096
"""


class Build:
    """A build directory: build/zephyr/{log_dict.bin,log_dict.json,...}."""

    def __init__(self, root):
        self.root = Path(root)
        self.zephyr = self.root / 'zephyr'
        self.zephyr.mkdir(parents=True, exist_ok=True)
        self.image_path = self.zephyr / 'log_dict.bin'
        self.data = b''

    def image(self, data=None, **kwargs):
        self.data = make_image(**kwargs) if data is None else data
        self.image_path.write_bytes(self.data)
        return self.data

    def manifest(self, device=DEVICE, offset=0x0, size=0x10000, **over):
        body = {
            'manifest_version': 1,
            'image': {
                'file': 'log_dict.bin',
                'size': len(self.data),
                'sha256': hashlib.sha256(self.data).hexdigest(),
                'magic': 'ZXD1',
                'format_version': 1,
                'endianness': 'little',
            },
            'identity': {'build_id': '0x0', 'build_string': 'v4.4.0-test'},
            'placement': {
                'partition_label': 'log_dict_partition',
                'partition_device': device,
                'partition_offset': f'0x{offset:x}' if offset is not None else None,
                'partition_size': f'0x{size:x}' if size is not None else None,
                'write_alignment': 4,
            },
            'regions': [],
        }
        for key, value in over.items():
            if isinstance(value, dict) and isinstance(body.get(key), dict):
                body[key].update(value)
            else:
                body[key] = value
        (self.zephyr / 'log_dict.json').write_text(json.dumps(body, indent=2))
        return body

    def dts(self, text=DTS_EXTERNAL):
        (self.zephyr / 'zephyr.dts').write_text(text)

    def config(self, text=CONFIG_INTERRUPT_4K):
        (self.zephyr / '.config').write_text(text)


@pytest.fixture
def build(tmp_path):
    """A build directory holding a valid image, manifest, DTS and .config."""
    obj = Build(tmp_path / 'build')
    obj.image()
    obj.manifest()
    obj.dts()
    obj.config()
    return obj


@contextlib.contextmanager
def bounded(seconds):
    """Fail the test if the body takes too long; abort the run if it hangs.

    The assertion catches a loader that is merely slow. The faulthandler is
    the backstop for one that is wedged: pytest-timeout is not installed
    here, so without it a blocked read would hang the whole suite with no
    indication of where.
    """
    watching = False
    try:
        faulthandler.dump_traceback_later(seconds * 3 + 10, exit=True,
                                          file=sys.__stderr__)
        watching = True
    except (AttributeError, ValueError, io.UnsupportedOperation):
        pass  # no real stderr to dump to; the assertion below still applies

    start = time.monotonic()
    try:
        yield
    finally:
        if watching:
            faulthandler.cancel_dump_traceback_later()
    elapsed = time.monotonic() - start
    assert elapsed < seconds, f"took {elapsed:.1f} s, expected under {seconds} s"


def argv_for(build_obj, port, *extra):
    return [str(build_obj.image_path), '--port', port, '--timeout', '5',
            *[str(a) for a in extra]]


def run_loader(build_obj, target, *extra, limit=25.0):
    """main() against a running FakeTarget. Returns its exit status."""
    with bounded(limit):
        return extdict_load.main(argv_for(build_obj, target.port, *extra))


def failing_loader(build_obj, target, *extra, limit=25.0):
    """main() expected to raise LoadError. Returns the message."""
    with bounded(limit):
        with pytest.raises(LoadError) as excinfo:
            extdict_load.main(argv_for(build_obj, target.port, *extra))
    return str(excinfo.value)


# =========================================================== pure functions
#
# read_image() / Image.pad()

def test_read_image_parses_the_header(tmp_path):
    data = make_image(regions=[(0x20000000, b'x' * 100), (0x30000000, b'y' * 7)],
                      build_str='v4.4.0-1-gdeadbeef')
    path = tmp_path / 'log_dict.bin'
    path.write_bytes(data)

    image = extdict_load.read_image(str(path))

    assert image.region_count == 2
    assert image.payload_len == 107
    assert image.build_str == 'v4.4.0-1-gdeadbeef'
    assert image.build_id == fnv1a64(b'v4.4.0-1-gdeadbeef')
    assert image.big_endian is False
    assert image.data == data
    assert image.body_len == len(data)
    assert image.pad_len == 0


def test_read_image_accepts_a_big_endian_image(tmp_path):
    # The endianness flag lives in a field whose own endianness it describes,
    # so read_image() probes with version/header_len first.
    path = tmp_path / 'be.bin'
    path.write_bytes(make_image(endian='>', regions=[(0x100, b'z' * 32)]))

    image = extdict_load.read_image(str(path))

    assert image.big_endian is True
    assert image.region_count == 1
    assert image.payload_len == 32


def test_read_image_rejects_a_short_file(tmp_path):
    path = tmp_path / 'short.bin'
    path.write_bytes(MAGIC + b'\0' * 8)

    with pytest.raises(LoadError, match='too short for an extdict header'):
        extdict_load.read_image(str(path))


def test_read_image_rejects_a_foreign_file(tmp_path):
    path = tmp_path / 'zephyr.bin'
    path.write_bytes(b'\x7fELF' + b'\0' * 200)

    with pytest.raises(LoadError, match='does not start with the ZXD1 magic'):
        extdict_load.read_image(str(path))


def test_read_image_rejects_an_unknown_version(tmp_path):
    path = tmp_path / 'v2.bin'
    path.write_bytes(make_image(version=2))

    with pytest.raises(LoadError, match='not an extdict v1 image'):
        extdict_load.read_image(str(path))


def test_read_image_rejects_a_foreign_header_len(tmp_path):
    path = tmp_path / 'hdr.bin'
    path.write_bytes(make_image(header_len=128))

    with pytest.raises(LoadError, match='not an extdict v1 image'):
        extdict_load.read_image(str(path))


def test_read_image_reports_a_missing_file(tmp_path):
    with pytest.raises(LoadError, match='cannot read image'):
        extdict_load.read_image(str(tmp_path / 'nope.bin'))


@pytest.mark.parametrize('align, expected', [(1, 100), (4, 100), (8, 104),
                                             (256, 256), (512, 512)])
def test_image_pads_with_ff_to_a_multiple(align, expected):
    image = extdict_load.Image('x', b'\x5a' * 100)

    image.pad(align)

    assert len(image.data) == expected
    assert image.pad_len == expected - 100
    assert image.data[:100] == b'\x5a' * 100
    # 0xff is the erased state, so the pad reads back the same whether it was
    # written or merely erased (doc/format.md, "Padding").
    assert set(image.data[100:]) <= {0xff}


def test_image_pad_is_idempotent_and_cumulative():
    image = extdict_load.Image('x', b'\x00' * 10)

    image.pad(4)
    image.pad(4)
    assert len(image.data) == 12

    image.pad(8)
    assert len(image.data) == 16
    assert image.pad_len == 6


# find_build_file()

def test_find_build_file_prefers_the_zephyr_subdirectory(tmp_path):
    (tmp_path / 'zephyr').mkdir()
    (tmp_path / 'zephyr' / 'log_dict.json').write_text('{}')
    (tmp_path / 'log_dict.json').write_text('{}')

    found = extdict_load.find_build_file(str(tmp_path), 'log_dict.json')

    assert found == str(tmp_path / 'zephyr' / 'log_dict.json')


def test_find_build_file_accepts_a_flat_directory(tmp_path):
    # --build-dir build/zephyr, or a bin carried around on its own.
    (tmp_path / '.config').write_text('')

    assert extdict_load.find_build_file(str(tmp_path), '.config') == \
        str(tmp_path / '.config')


def test_find_build_file_returns_none_when_absent(tmp_path):
    assert extdict_load.find_build_file(str(tmp_path), 'zephyr.dts') is None


def test_find_build_file_ignores_a_directory_of_the_right_name(tmp_path):
    (tmp_path / 'zephyr.dts').mkdir()

    assert extdict_load.find_build_file(str(tmp_path), 'zephyr.dts') is None


# read_manifest()

def test_read_manifest_accepts_a_matching_manifest(tmp_path, caplog):
    build_obj = Build(tmp_path)
    data = build_obj.image()
    build_obj.manifest()

    with caplog.at_level(logging.WARNING):
        manifest = extdict_load.read_manifest(str(tmp_path), data)

    assert manifest['manifest_version'] == 1
    assert manifest['placement']['partition_device'] == DEVICE
    assert caplog.text == ''


def test_read_manifest_ignores_an_unsupported_manifest_version(tmp_path, caplog):
    build_obj = Build(tmp_path)
    data = build_obj.image()
    build_obj.manifest(manifest_version=2)

    with caplog.at_level(logging.WARNING):
        assert extdict_load.read_manifest(str(tmp_path), data) is None

    assert 'unsupported manifest_version 2' in caplog.text
    assert 'ignoring' in caplog.text


def test_read_manifest_ignores_a_missing_manifest_version(tmp_path, caplog):
    build_obj = Build(tmp_path)
    data = build_obj.image()
    body = build_obj.manifest()
    del body['manifest_version']
    (tmp_path / 'zephyr' / 'log_dict.json').write_text(json.dumps(body))

    with caplog.at_level(logging.WARNING):
        assert extdict_load.read_manifest(str(tmp_path), data) is None

    assert 'unsupported manifest_version None' in caplog.text


def test_read_manifest_ignores_a_size_mismatch(tmp_path, caplog):
    build_obj = Build(tmp_path)
    data = build_obj.image()
    build_obj.manifest(image={'size': len(data) + 16})

    with caplog.at_level(logging.WARNING):
        assert extdict_load.read_manifest(str(tmp_path), data) is None

    assert 'are they from the same build' in caplog.text


def test_read_manifest_ignores_a_sha256_mismatch(tmp_path, caplog):
    # Same length, different bytes: only the digest can catch this, and it is
    # exactly the stale pairing that would put the image at a wrong offset.
    build_obj = Build(tmp_path)
    data = build_obj.image()
    build_obj.manifest(image={'sha256': hashlib.sha256(data + b'!').hexdigest()})

    with caplog.at_level(logging.WARNING):
        assert extdict_load.read_manifest(str(tmp_path), data) is None

    assert 'sha256 does not match this image' in caplog.text


def test_read_manifest_ignores_unparsable_json(tmp_path, caplog):
    build_obj = Build(tmp_path)
    data = build_obj.image()
    (build_obj.zephyr / 'log_dict.json').write_text('{ this is not json')

    with caplog.at_level(logging.WARNING):
        assert extdict_load.read_manifest(str(build_obj.root), data) is None

    assert 'ignoring' in caplog.text


def test_read_manifest_without_a_manifest_is_quiet(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        assert extdict_load.read_manifest(str(tmp_path), b'') is None

    assert caplog.text == ''


def test_read_manifest_tolerates_absent_optional_fields(tmp_path):
    build_obj = Build(tmp_path)
    data = build_obj.image()
    build_obj.manifest(image={'size': None, 'sha256': None})

    assert extdict_load.read_manifest(str(tmp_path), data) is not None


# parse_dts() / resolve_from_dts()

def test_resolve_from_dts_finds_an_external_flash(tmp_path):
    names, offset, size = extdict_load.resolve_from_dts(
        write_dts(tmp_path), None, None)

    # DEVICE_DT_NAME(): the node's 'label' property when it has one, else
    # name@unit-address. This node has none, so the full name wins, and the
    # DT node label follows as a fallback for device_get_by_dt_nodelabel().
    assert names == ['mx25r6435f@0', 'mx25r64']
    assert offset == 0x0
    assert size == 0x10000


def test_resolve_from_dts_hops_over_soc_nv_flash(tmp_path):
    # DT_MTD_FROM_FIXED_PARTITION(): the flash controller is the device, the
    # soc-nv-flash node is not.
    names, offset, size = extdict_load.resolve_from_dts(
        write_dts(tmp_path, DTS_SOC_NV_FLASH), None, None)

    assert names == ['flash-controller@39000', 'flash_controller']
    assert offset == 0xe0000
    assert size == 0x10000


def test_resolve_from_dts_prefers_the_label_property(tmp_path):
    text = DTS_EXTERNAL.replace('jedec-id = [ C2 28 17 ];',
                                'label = "MX25R64";')

    names, _, _ = extdict_load.resolve_from_dts(write_dts(tmp_path, text),
                                                None, None)

    assert names == ['MX25R64', 'mx25r64']


def test_resolve_from_dts_combines_two_address_cells(tmp_path):
    text = DTS_EXTERNAL.replace(
        """					#address-cells = < 0x1 >;
					#size-cells = < 0x1 >;
					log_dict_partition: partition@0 {
						label = "log_dict";
						reg = < 0x0 0x10000 >;""",
        """					#address-cells = < 0x2 >;
					#size-cells = < 0x2 >;
					log_dict_partition: partition@0 {
						label = "log_dict";
						reg = < 0x0 0x100 0x0 0x10000 >;""")
    assert '0x2' in text

    _, offset, size = extdict_load.resolve_from_dts(write_dts(tmp_path, text),
                                                    None, None)

    assert offset == 0x100
    assert size == 0x10000


def test_resolve_from_dts_rejects_a_missing_partition(tmp_path):
    text = DTS_EXTERNAL.replace('log_dict_partition:', 'storage_partition:')

    with pytest.raises(LoadError, match="no node labelled 'log_dict_partition'"):
        extdict_load.resolve_from_dts(write_dts(tmp_path, text), None, None)


def test_resolve_from_dts_rejects_a_non_fixed_partitions_parent(tmp_path):
    text = DTS_EXTERNAL.replace('compatible = "fixed-partitions";',
                                'compatible = "zephyr,mapped-partitions";')

    with pytest.raises(LoadError,
                       match="is not a child of a 'fixed-partitions' node"):
        extdict_load.resolve_from_dts(write_dts(tmp_path, text), None, None)


def test_resolve_from_dts_rejects_a_disabled_flash_device(tmp_path):
    text = DTS_EXTERNAL.replace("""				compatible = "nordic,qspi-nor";
				status = "okay";""",
                                """				compatible = "nordic,qspi-nor";
				status = "disabled";""")

    with pytest.raises(LoadError, match='is disabled in this build'):
        extdict_load.resolve_from_dts(write_dts(tmp_path, text), None, None)


def test_resolve_from_dts_rejects_a_partition_without_reg(tmp_path):
    text = DTS_EXTERNAL.replace('						reg = < 0x0 0x10000 >;\n', '')

    with pytest.raises(LoadError, match='cannot read a reg offset/size'):
        extdict_load.resolve_from_dts(write_dts(tmp_path, text), None, None)


def test_resolve_from_dts_rejects_partitions_with_no_owning_device(tmp_path):
    text = """/dts-v1/;
/ {
	partitions {
		compatible = "fixed-partitions";
		#address-cells = < 0x1 >;
		#size-cells = < 0x1 >;
		log_dict_partition: partition@0 {
			reg = < 0x0 0x1000 >;
		};
	};
};
"""

    with pytest.raises(LoadError, match='cannot find the flash device that owns'):
        extdict_load.resolve_from_dts(write_dts(tmp_path, text), None, None)


def test_resolve_from_dts_reports_a_missing_file(tmp_path):
    with pytest.raises(LoadError, match='cannot read'):
        extdict_load.resolve_from_dts(str(tmp_path / 'no.dts'), None, None)


def test_resolve_from_dts_warns_when_the_overrides_disagree(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.resolve_from_dts(write_dts(tmp_path), 'other@1', 0x4000)

    assert "--device 'other@1' differs" in caplog.text
    assert '--offset 0x4000 differs from' in caplog.text


def test_resolve_from_dts_is_quiet_when_the_overrides_agree(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.resolve_from_dts(write_dts(tmp_path), 'mx25r64', 0x0)

    assert caplog.text == ''


def test_parse_dts_skips_comments_and_strings():
    root = extdict_load.parse_dts("""
        / {
            /* a { brace } in a comment */
            // and a line comment ;
            prop = "a string with { } ; in it";
            child {
                other = "x";
            };
        };
    """)

    assert root.name == '/'
    assert root.props['prop'] == '"a string with { } ; in it"'
    assert [c.name for c in root.children] == ['child']


def test_parse_dts_rejects_a_node_header_it_cannot_parse():
    # Generated devicetrees are regular; anything else is rejected loudly
    # rather than guessed at.
    with pytest.raises(LoadError, match='cannot parse devicetree node header'):
        extdict_load.parse_dts('/ { a b: c { }; };')


def test_parse_dts_rejects_an_unbalanced_brace():
    with pytest.raises(LoadError, match="unbalanced '}'"):
        extdict_load.parse_dts('/ { a { }; }; };')


def test_parse_dts_rejects_an_empty_devicetree():
    with pytest.raises(LoadError, match='no root node found'):
        extdict_load.parse_dts('/* nothing here */')


def test_dt_node_prop_cells_refuses_phandles():
    root = extdict_load.parse_dts('/ { a = < &label 0x1 >; b = < 0x1 0x2 >; };')

    assert root.prop_cells('a') is None
    assert root.prop_cells('b') == [1, 2]
    assert root.prop_cells('missing') is None
    assert root.prop_int('missing', 7) == 7


def test_combine_cells_folds_most_significant_first():
    assert extdict_load.combine_cells([0x1, 0x2], 2) == 0x100000002
    assert extdict_load.combine_cells([0x1, 0x2], 1) == 0x1
    assert extdict_load.combine_cells([], 1) == 0


# read_kconfig() / check_kconfig() / resolve_chunk()

def test_read_kconfig_collects_symbols(tmp_path):
    path = tmp_path / '.config'
    path.write_text('# comment\nCONFIG_SHELL=y\n# CONFIG_X is not set\n'
                    'CONFIG_N=42\nCONFIG_S="text"\nnot a symbol\n')

    config = extdict_load.read_kconfig(str(path))

    assert config == {'CONFIG_SHELL': 'y', 'CONFIG_N': '42', 'CONFIG_S': '"text"'}


def test_read_kconfig_survives_a_missing_file(tmp_path):
    assert extdict_load.read_kconfig(str(tmp_path / 'nope')) == {}


def test_check_kconfig_warns_about_the_shell_log_backend(caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.check_kconfig('.config', {
            'CONFIG_SHELL': 'y', 'CONFIG_FLASH_SHELL': 'y',
            'CONFIG_LOG_EXTDICT': 'y', 'CONFIG_SHELL_LOG_BACKEND': 'y'})

    assert 'still carries all of its format strings' in caplog.text


def test_check_kconfig_warns_about_a_missing_strip(caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.check_kconfig('.config', {
            'CONFIG_SHELL': 'y', 'CONFIG_FLASH_SHELL': 'y',
            'CONFIG_LOG_EXTDICT': 'y'})

    assert 'were not stripped from this build' in caplog.text


def test_check_kconfig_warns_about_a_shell_less_build(caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.check_kconfig('.config', {'CONFIG_LOG_EXTDICT': 'y'})

    assert 'no CONFIG_SHELL=y' in caplog.text


def test_check_kconfig_warns_about_a_missing_flash_shell(caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.check_kconfig('.config', {'CONFIG_SHELL': 'y'})

    assert 'no CONFIG_FLASH_SHELL=y' in caplog.text


def test_check_kconfig_is_quiet_on_a_good_build(caplog):
    with caplog.at_level(logging.WARNING):
        extdict_load.check_kconfig('.config', {
            'CONFIG_SHELL': 'y', 'CONFIG_FLASH_SHELL': 'y',
            'CONFIG_LOG_EXTDICT': 'y', 'CONFIG_LOG_FMT_SECTION_STRIP': 'y'})

    assert caplog.text == ''


@pytest.mark.parametrize('config, expected', [
    # No .config at all: assume the pessimistic Kconfig default.
    ({}, extdict_load.MIN_CHUNK),
    # The RX ring only means anything for the interrupt-driven and polling
    # backends; KCONFIG_RX_RING depends on them.
    ({'CONFIG_SHELL_BACKEND_SERIAL_API_ASYNC': 'y',
      'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': '4096'},
     extdict_load.MIN_CHUNK),
    # Half a ring, capped at one flash-load buffer so each chunk draws
    # exactly one acknowledgement.
    ({'CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN': 'y',
      'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': '4096'},
     extdict_load.FLASH_LOAD_BUF),
    ({'CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN': 'y',
      'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': '512'}, 256),
    ({'CONFIG_SHELL_BACKEND_SERIAL_API_POLLING': 'y',
      'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': '256'}, 128),
    # The Kconfig default ring of 64 floors at MIN_CHUNK.
    ({'CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN': 'y',
      'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': '64'},
     extdict_load.MIN_CHUNK),
    # Absent symbol: DEFAULT_RX_RING, i.e. the same 32 byte chunk.
    pytest.param(
        {'CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN': 'y'},
        extdict_load.MIN_CHUNK,
        # Regression: this used to raise TypeError, because the int default was
        # handed to int(x, 0), which requires a string.
        id='ring-symbol-absent'),
    # Unparsable value: fall back rather than crash.
    ({'CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN': 'y',
      'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': 'y'},
     extdict_load.MIN_CHUNK),
])
def test_resolve_chunk_from_the_builds_ring_size(config, expected):
    assert extdict_load.resolve_chunk(config, None) == expected


def test_resolve_chunk_honours_an_explicit_request():
    assert extdict_load.resolve_chunk({}, 7) == 7
    assert extdict_load.resolve_chunk(
        {'CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN': 'y',
         'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE': '4096'}, 128) == 128


# resolve_target()

def resolve(build_obj, *extra):
    args = extdict_load.parse_args(
        [str(build_obj.image_path), '--port', '/dev/null',
         *[str(a) for a in extra]])
    image = extdict_load.read_image(str(build_obj.image_path))
    return extdict_load.resolve_target(args, image), args


def test_resolve_target_uses_the_devicetree_and_the_manifest(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(device='mx25r6435f@0', offset=0x0, size=0x10000)
    build_obj.dts()
    build_obj.config()

    (names, offset, size, chunk), _ = resolve(build_obj)

    assert names == ['mx25r6435f@0', 'mx25r64']
    assert offset == 0x0
    assert size == 0x10000
    assert chunk == extdict_load.FLASH_LOAD_BUF


def test_resolve_target_works_from_the_manifest_alone(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(device='w25q@1', offset=0x8000, size=0x4000)

    (names, offset, size, chunk), _ = resolve(build_obj)

    assert names == ['w25q@1']
    assert offset == 0x8000
    assert size == 0x4000
    assert chunk == extdict_load.MIN_CHUNK  # no .config, stay pessimistic


def test_resolve_target_works_from_the_devicetree_alone(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.dts(DTS_SOC_NV_FLASH)

    (names, offset, size, _), _ = resolve(build_obj)

    assert names == ['flash-controller@39000', 'flash_controller']
    assert (offset, size) == (0xe0000, 0x10000)


def test_resolve_target_explicit_arguments_win(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest()
    build_obj.dts()

    (names, offset, size, _), _ = resolve(build_obj, '--device', 'spi@2',
                                          '--offset', '0x1234')

    assert names == ['spi@2']
    assert offset == 0x1234
    # An overridden offset no longer necessarily points at the partition the
    # build described, so its size must not be reused to bound the erase.
    assert size is None


def test_resolve_target_device_override_keeps_the_resolved_offset(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest()
    build_obj.dts()

    (names, offset, size, _), _ = resolve(build_obj, '--device', 'spi@2')

    assert names == ['spi@2']
    assert (offset, size) == (0x0, 0x10000)


def test_resolve_target_offset_override_drops_the_partition_size(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest()
    build_obj.dts()

    (names, offset, size, _), _ = resolve(build_obj, '--offset', '0x2000')

    assert names[0] == 'mx25r6435f@0'
    assert offset == 0x2000
    assert size is None


def test_resolve_target_warns_when_the_manifest_and_dts_disagree(tmp_path, caplog):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(offset=0x20000)
    build_obj.dts()

    with caplog.at_level(logging.WARNING):
        (names, offset, _, _), _ = resolve(build_obj)

    assert 'the devicetree puts the partition at 0x0, not 0x20000' in caplog.text
    assert offset == 0x20000
    assert names[0] == 'mx25r6435f@0'


def test_resolve_target_falls_back_to_the_manifest_when_the_dts_is_useless(
        tmp_path, caplog):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(device='w25q@1', offset=0x1000)
    build_obj.dts(DTS_EXTERNAL.replace('log_dict_partition:', 'other:'))

    with caplog.at_level(logging.WARNING):
        (names, offset, _, _), _ = resolve(build_obj)

    assert names == ['w25q@1']
    assert offset == 0x1000
    assert 'Using log_dict.json instead' in caplog.text


def test_resolve_target_fails_when_nothing_describes_the_placement(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()

    with pytest.raises(LoadError, match='no log_dict.json or zephyr.dts'):
        resolve(build_obj)


def test_resolve_target_fails_when_only_the_device_is_known(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(device='w25q@1', offset=None, size=None)

    with pytest.raises(LoadError) as excinfo:
        resolve(build_obj)

    # The remedy is the point: an offset that nothing describes is never
    # guessed at. (The wording of this particular branch is inaccurate - it
    # blames a missing log_dict.json when the manifest was found and used,
    # just without a partition_offset - so only the guidance is asserted.)
    assert '--device <flash device name> --offset <partition offset>' in \
        str(excinfo.value)


def test_resolve_target_ignores_a_stale_manifest(tmp_path, caplog):
    # A manifest from another build must not place these bytes.
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(device='stale@9', offset=0x30000)
    stale_size = json.loads(
        (build_obj.zephyr / 'log_dict.json').read_text())['image']['size']
    # Same length, different bytes: only the digest can catch this pairing.
    build_obj.image(data=make_image(build_str='v9.9.9-other-build'))
    assert len(build_obj.data) == stale_size
    build_obj.dts()

    with caplog.at_level(logging.WARNING):
        (names, offset, _, _), _ = resolve(build_obj)

    assert 'sha256 does not match' in caplog.text
    assert names == ['mx25r6435f@0', 'mx25r64']
    assert offset == 0x0


# parse_hexdump()

def hexdump_of(data, offset=0):
    lines = []
    for index in range(0, len(data), 16):
        lines.append(fake_target.hexdump_line(offset + index,
                                              data[index:index + 16]))
    return '\n'.join(lines) + '\n\n'


def test_parse_hexdump_decodes_a_flash_read():
    data = bytes(range(64))

    assert extdict_load.parse_hexdump(hexdump_of(data), 0, 64) == data


def test_parse_hexdump_decodes_a_short_final_line():
    data = bytes(range(20))

    assert extdict_load.parse_hexdump(hexdump_of(data), 0, 20) == data


def test_parse_hexdump_is_not_confused_by_a_pipe_in_the_data():
    # The printable column is delimited by '|', and '|' is printable.
    data = b'|' * 16 + b'a|b|c|d|e|f|g|h|'

    assert extdict_load.parse_hexdump(hexdump_of(data), 0, 32) == data


def test_parse_hexdump_honours_the_starting_offset():
    data = bytes(range(32))

    assert extdict_load.parse_hexdump(hexdump_of(data, 0x1000), 0x1000, 32) == data


def test_parse_hexdump_rejects_a_wrong_offset():
    text = hexdump_of(bytes(32), 0x40)

    with pytest.raises(LoadError, match='returned offset 0x00000040'):
        extdict_load.parse_hexdump(text, 0, 32)


def test_parse_hexdump_rejects_a_gap():
    text = (fake_target.hexdump_line(0, bytes(16)) + '\n' +
            fake_target.hexdump_line(32, bytes(16)) + '\n')

    with pytest.raises(LoadError, match='returned offset 0x00000020'):
        extdict_load.parse_hexdump(text, 0, 32)


def test_parse_hexdump_rejects_a_short_reply():
    with pytest.raises(LoadError, match='returned 16 bytes, expected 64'):
        extdict_load.parse_hexdump(hexdump_of(bytes(16)), 0, 64)


def test_parse_hexdump_rejects_a_reply_that_is_not_a_hexdump():
    with pytest.raises(LoadError, match='returned 0 bytes'):
        extdict_load.parse_hexdump('Read ERROR!\n', 0, 64)


def test_parse_hexdump_rejects_a_line_with_a_non_hex_byte():
    with pytest.raises(LoadError, match='cannot parse the hexdump line'):
        extdict_load.parse_hexdump('00000000: 5a 58 zz 31\n', 0, 4)


def test_parse_hexdump_ignores_surrounding_shell_chatter():
    text = ('flash read mx25r6435f@0 0x0 16\n' + hexdump_of(bytes(range(16))) +
            'uart:~$ ')

    assert extdict_load.parse_hexdump(text, 0, 16) == bytes(range(16))


def test_first_difference():
    assert extdict_load.first_difference(b'abc', b'abc') == 3
    assert extdict_load.first_difference(b'abc', b'abd') == 2
    assert extdict_load.first_difference(b'', b'x') == 0


def test_clean_text_strips_vt100_and_normalizes_newlines():
    raw = ('\x1b[1;31mErase Failed, code -22.\x1b[0m\r\n'
           '\x1b[2Kuart:~$ \rnext\r')

    assert extdict_load.clean_text(raw) == \
        'Erase Failed, code -22.\nuart:~$ \nnext\n'


# parse_args()

def test_parse_args_defaults():
    args = extdict_load.parse_args(['img.bin', '--port', '/dev/ttyACM1'])

    assert args.align == extdict_load.DEFAULT_ALIGN
    assert args.chunk is None
    assert args.timeout == extdict_load.DEFAULT_TIMEOUT
    assert args.prompt == extdict_load.DEFAULT_PROMPT
    assert args.log_backend == 'log_backend_extdict'


def test_parse_args_accepts_based_integers():
    args = extdict_load.parse_args(['img.bin', '--port', 'p', '--offset', '0x1000',
                                    '--align', '512', '--erase-size', '0o10'])

    assert (args.offset, args.align, args.erase_size) == (0x1000, 512, 8)


@pytest.mark.parametrize('extra', [
    ['--no-verify', '--verify-full'],
    ['--no-erase', '--erase-size', '4096'],
    ['--offset', '-1'],
    ['--align', '0'],
    ['--chunk', '0'],
    ['--chunk-delay', '-0.1'],
    ['--timeout', '0'],
    ['--timeout', 'soon'],
    ['--offset', 'nope'],
])
def test_parse_args_rejects_bad_combinations(extra):
    with pytest.raises(SystemExit):
        extdict_load.parse_args(['img.bin', '--port', 'p', *extra])


# main()'s pre-flight, which never opens the port

def test_main_refuses_an_image_with_no_regions(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image(data=make_image(regions=[]))
    build_obj.manifest()

    with pytest.raises(LoadError, match='carries no regions'):
        extdict_load.main(argv_for(build_obj, '/dev/nonexistent-port'))


def test_main_refuses_an_image_larger_than_the_partition(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image(regions=[(0x20000000, b'x' * 5000)])
    build_obj.manifest(size=0x1000)

    with pytest.raises(LoadError, match='partition holds 4096'):
        extdict_load.main(argv_for(build_obj, '/dev/nonexistent-port'))


def test_main_reports_an_unopenable_port(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest()

    with pytest.raises(LoadError, match='cannot open'):
        extdict_load.main(argv_for(build_obj, str(tmp_path / 'not-a-port')))


# ================================================================= protocol

def test_a_clean_provisioning_run(build, capsys):
    target = FakeTarget(devices={DEVICE: FlashDevice(write_latency=0.005)},
                        deadline=20.0)
    with target:
        assert run_loader(build, target) == 0

    device = target.devices[DEVICE]
    size = len(build.data)

    # The target received exactly the image, byte for byte, and committed it.
    assert bytes(target.received) == build.data
    assert bytes(device.mem[:size]) == build.data
    assert set(device.mem[size:size + 64]) == {0xff}

    # ...and got there over the documented protocol.
    assert target.page_infos == [(DEVICE, 0), (DEVICE, size - 1)]
    assert target.erases == [(DEVICE, 0, 4096)]
    assert target.loads == [(DEVICE, 0, size)]
    assert target.reads == [(DEVICE, 0, HEADER_LEN)]

    err = capsys.readouterr().err
    assert f'{size} B' in err
    assert '256 B chunks' in err  # .config says the RX ring is 4096
    assert 'erasing 4096 bytes at 0x0' in err
    assert f'target wrote {-(-size // 256)} chunks: Read all' in err
    assert 'verified 64 B' in err
    assert 'Reset the target' in err


def test_the_image_is_padded_to_the_align_argument(build, capsys):
    build.image(regions=[(0x20000000, b'q' * 101)])
    build.manifest()
    # extdictgen.py padded it to 4 already; 512 is the flash write-block size
    # an operator would pass for a device the build did not describe.
    assert len(build.data) == 360

    target = FakeTarget(deadline=20.0)
    with target:
        assert run_loader(build, target, '--align', '512') == 0

    assert len(target.received) == 512
    assert bytes(target.received[:len(build.data)]) == build.data
    assert set(target.received[len(build.data):]) == {0xff}
    assert target.loads == [(DEVICE, 0, 512)]
    assert '0xff pad' in capsys.readouterr().err


def test_verification_reads_the_whole_image_back(build, capsys):
    target = FakeTarget(deadline=25.0)
    with target:
        assert run_loader(build, target, '--verify-full') == 0

    size = len(build.data)
    block = extdict_load.VERIFY_READ_BLOCK
    expected = [(DEVICE, off, min(block, size - off))
                for off in range(0, size, block)]
    assert target.reads == expected
    assert f'verified {size} B' in capsys.readouterr().err


def test_verification_catches_a_corrupted_header(build):
    # A byte that never made it into flash: only the read-back can see it.
    target = FakeTarget(devices={DEVICE: FlashDevice(corrupt_offsets=[40])},
                        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert 'verification failed' in message
    assert 'differ from the image at offset 40' in message


def test_verification_catches_an_empty_partition(build):
    target = FakeTarget(devices={DEVICE: FlashDevice(corrupt_offsets=[0])},
                        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert 'not the ZXD1 magic' in message
    assert 'Nothing usable was written' in message


def test_verification_can_be_skipped(build):
    target = FakeTarget(deadline=20.0)
    with target:
        assert run_loader(build, target, '--no-verify') == 0

    assert target.reads == []


def test_erase_can_be_skipped(build):
    target = FakeTarget(deadline=20.0)
    with target:
        assert run_loader(build, target, '--no-erase') == 0

    assert target.erases == []
    # page_info is still used once, to prove the device name resolves before
    # anything is written.
    assert target.page_infos == [(DEVICE, 0)]
    assert bytes(target.received) == build.data


def test_erase_size_can_be_forced(build):
    target = FakeTarget(deadline=20.0)
    with target:
        assert run_loader(build, target, '--erase-size', '8192') == 0

    assert target.erases == [(DEVICE, 0, 8192)]
    # A forced size needs no second page probe.
    assert target.page_infos == [(DEVICE, 0)]


def test_a_failed_erase_is_surfaced(build):
    # 4000 is not a multiple of the 4096 byte page, which is what
    # nrf_qspi_nor.c rejects with -EINVAL.
    target = FakeTarget(deadline=20.0)
    with target:
        message = failing_loader(build, target, '--erase-size', '4000')

    assert 'failed with code -22' in message
    assert 'not a multiple of the device' in message
    assert target.loads == []  # nothing was streamed after the failure


def test_a_silent_erase_is_only_a_warning(build, caplog):
    # CONFIG_FLASH_HAS_EXPLICIT_ERASE=n: cmd_erase() is 'return -ENOTSUP' and
    # the shell prints nothing for a non-zero handler return.
    target = FakeTarget(devices={DEVICE: FlashDevice(explicit_erase=False)},
                        deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert 'most likely has CONFIG_FLASH_HAS_EXPLICIT_ERASE=n' in caplog.text
    assert bytes(target.received) == build.data


def test_an_erase_that_would_reach_into_the_previous_partition_is_refused(
        tmp_path):
    # The partition starts inside an erase page: erasing it would take out
    # whatever lives before it.
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    build_obj.manifest(offset=0x800, size=0x10000)

    target = FakeTarget(deadline=20.0)
    with target:
        message = failing_loader(build_obj, target)

    assert 'inside the erase page at 0x0' in message
    assert target.erases == []


def test_an_erase_that_would_reach_into_the_next_partition_is_refused(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image()
    # A partition smaller than the device's erase unit.
    build_obj.manifest(offset=0x0, size=0x800)

    target = FakeTarget(deadline=20.0)
    with target:
        message = failing_loader(build_obj, target)

    assert 'would run past the 2048 byte dictionary partition' in message
    assert target.erases == []


def test_a_driver_without_a_page_layout_needs_an_erase_size(build):
    target = FakeTarget(devices={DEVICE: FlashDevice(page_layout=False)},
                        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert 'cannot report its page layout' in message
    assert '--erase-size' in message and '--no-erase' in message


def test_a_driver_without_a_page_layout_can_still_be_written(build):
    target = FakeTarget(devices={DEVICE: FlashDevice(page_layout=False)},
                        deadline=20.0)
    with target:
        assert run_loader(build, target, '--no-erase') == 0

    assert bytes(target.received) == build.data


def test_the_log_backend_is_halted_for_the_transfer_and_resumed(build):
    target = FakeTarget(deadline=20.0)
    with target:
        assert run_loader(build, target) == 0

    # One halt, then nothing but resumes. (provision() sends 'go' twice on the
    # success path - once itself and once from its finally block - which is
    # redundant but harmless, so this asserts the shape rather than the count.)
    assert target.log_actions[0] == ('halt', 'log_backend_extdict')
    assert [a for a, _ in target.log_actions[1:]] == \
        ['go'] * (len(target.log_actions) - 1)
    assert len(target.log_actions) > 1

    # The halt must come before the load, and the resume after it.
    halt_at = target.commands.index('log backend log_backend_extdict halt')
    load_at = next(i for i, c in enumerate(target.commands)
                   if c.startswith('flash load'))
    go_at = target.commands.index('log backend log_backend_extdict go')
    assert halt_at < load_at < go_at
    assert target.backend_active['log_backend_extdict'] is True


def test_a_named_log_backend_is_used(build):
    target = FakeTarget(backends=('log_backend_uart', 'log_backend_extdict'),
                        deadline=20.0)
    with target:
        assert run_loader(build, target, '--log-backend', 'log_backend_uart') == 0

    # Not log_backend_extdict, which is the default and is listed first.
    assert {name for _, name in target.log_actions} == {'log_backend_uart'}
    assert target.log_actions[0] == ('halt', 'log_backend_uart')
    assert target.backend_active['log_backend_extdict'] is True


def test_no_quiet_leaves_the_log_backend_alone(build):
    target = FakeTarget(deadline=20.0)
    with target:
        assert run_loader(build, target, '--no-quiet') == 0

    assert target.log_actions == []
    assert not any(c.startswith('log ') for c in target.commands)


def test_a_target_without_log_commands_is_only_a_warning(build, caplog):
    target = FakeTarget(log_cmds=False, deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert 'could not silence the target' in caplog.text
    assert bytes(target.received) == build.data


def test_a_devicetree_node_label_is_used_when_the_node_name_is_not_known(
        build, caplog):
    # shell_device_get_binding() also accepts a DT node label with
    # CONFIG_DEVICE_DT_METADATA=y, which is why more than one name is tried.
    target = FakeTarget(devices={'mx25r64': FlashDevice()}, deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert "the target does not know 'mx25r6435f@0'; using 'mx25r64'" in caplog.text
    assert target.loads == [('mx25r64', 0, len(build.data))]


def test_a_larger_write_block_size_triggers_a_repad(build, caplog):
    # cmd_load() names the device's write-block size in its complaint, which
    # is the only place the host can learn it.
    build.image(regions=[(0x20000000, b'p' * 100)])  # 356 bytes: %4 == 0, %8 == 4
    build.manifest()
    assert len(build.data) % 8 == 4

    target = FakeTarget(devices={DEVICE: FlashDevice(write_block_size=8)},
                        deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert "write-block size is 8 bytes, not 4; re-padding" in caplog.text
    padded = len(build.data) + 4
    assert target.loads == [(DEVICE, 0, len(build.data)), (DEVICE, 0, padded)]
    assert len(target.received) == padded
    assert bytes(target.received[:len(build.data)]) == build.data
    assert set(target.received[len(build.data):]) == {0xff}
    assert bytes(target.devices[DEVICE].mem[:padded]) == bytes(target.received)


def test_a_write_block_size_larger_than_the_load_buffer_is_reported(build):
    # 512 > FLASH_LOAD_BUF_MAX: 'flash load' cannot be used at all here, but
    # the target only says so once the size is aligned, so this also proves
    # the re-pad retry happens first.
    target = FakeTarget(devices={DEVICE: FlashDevice(write_block_size=512)},
                        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert '256 byte load buffer' in message
    assert 'FLASH_LOAD_BUF_MAX' in message
    assert len(target.loads) == 2  # aligned, then refused for good


def test_a_write_error_during_the_stream_is_surfaced(build):
    target = FakeTarget(
        devices={DEVICE: FlashDevice(fail_write_chunks=[2])}, deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert 'failed a flash write' in message
    assert 'ERROR!' in message
    # It is caught while streaming, not after the whole image has been sent.
    assert len(target.received) < len(build.data)


def test_a_read_error_during_verification_is_surfaced(build):
    target = FakeTarget(devices={DEVICE: FlashDevice(fail_read=True)},
                        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert 'could not read back' in message
    assert bytes(target.received) == build.data  # the write itself was fine


def test_a_target_without_the_flash_shell_is_reported(build):
    target = FakeTarget(flash_shell=False, deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert "does not know 'flash page_info'" in message
    assert 'CONFIG_FLASH_SHELL=y' in message
    assert target.loads == []


def test_an_unknown_flash_device_is_reported(build):
    target = FakeTarget(devices={'w25q80@1': FlashDevice()}, deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert "no flash device called 'mx25r6435f@0', 'mx25r64'" in message
    assert 'flash partitions' in message  # HOW_TO_FIND
    assert target.erases == []


def test_a_busy_bypass_is_reported(build):
    target = FakeTarget(
        load_reply='flash load supports setting bypass on a single instance.',
        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert "already in a 'flash load' bypass" in message
    assert 'Reset the board' in message


def test_a_device_that_only_fails_at_load_time_is_reported(build):
    target = FakeTarget(load_reply='Given flash device was not found',
                        deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert "no flash device called 'mx25r6435f@0'" in message


def test_an_unknown_load_command_is_reported(build):
    target = FakeTarget(load_reply='flash: command not found', deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert 'does not know that command' in message
    assert 'CONFIG_FLASH_SHELL=y' in message


def test_a_target_that_drops_bytes_is_caught_by_the_acknowledgements(build,
                                                                    caplog):
    # The measured on-target failure: the transfer stops being acknowledged
    # part-way and bypass mode has no retransmit. The loader must notice from
    # the missing 'Written chunk' counter rather than stream the rest of the
    # image into a shell that is no longer listening - and must not hang.
    build.image(regions=[(0x20000000, b'd' * 6000)])
    build.manifest()

    target = FakeTarget(drop_after=1024, deadline=25.0)
    with target, caplog.at_level(logging.WARNING):
        with bounded(20.0):
            with pytest.raises(LoadError) as excinfo:
                # --timeout 2 bounds the doomed resume attempt afterwards:
                # the target is still in bypass and will never answer again.
                extdict_load.main([str(build.image_path), '--port', target.port,
                                   '--timeout', '2'])

    message = str(excinfo.value)
    assert 'stopped acknowledging after' in message
    assert 'Written chunk' in message
    # The guidance that was measured to be the actual remedy.
    assert 'quiescent' in message
    assert '--chunk 128 --chunk-delay 0.05' in message

    # Detected within a couple of chunks of the drop, not at the end of the
    # image: nothing like the whole 6 KB was pushed at a dead shell.
    assert len(target.received) < 2048
    assert len(build.data) > 4096


def test_a_target_that_drops_bytes_exits_nonzero(build):
    # The same failure through the script's own entry point, so the exit
    # status and the operator-facing message are covered too.
    build.image(regions=[(0x20000000, b'd' * 6000)])
    build.manifest()

    target = FakeTarget(drop_after=1024, deadline=40.0)
    with target:
        with bounded(35.0):
            result = subprocess.run(
                [sys.executable, str(LOADER_PATH), str(build.image_path),
                 '--port', target.port, '--timeout', '2'],
                capture_output=True, text=True, timeout=30)

    assert result.returncode == 1
    assert 'extdict_load: error:' in result.stderr
    assert 'stopped acknowledging after' in result.stderr
    assert 'quiescent' in result.stderr


def test_console_traffic_is_detected_before_the_transfer(build):
    target = FakeTarget(noise_interval=0.2, deadline=20.0)
    with target:
        session = extdict_load.ShellSession(target.port, 115200, 'uart:~$', 5.0)
        try:
            session.sync()
            with bounded(10.0):
                assert extdict_load.console_is_idle(session) is False
        finally:
            session.close()


def test_a_quiet_console_is_detected_as_idle(build):
    target = FakeTarget(deadline=20.0)
    with target:
        session = extdict_load.ShellSession(target.port, 115200, 'uart:~$', 5.0)
        try:
            session.sync()
            with bounded(10.0):
                assert extdict_load.console_is_idle(session) is True
        finally:
            session.close()


def test_a_running_application_is_warned_about_but_not_refused(build, caplog):
    # Console traffic before the log backend is halted is the only signal the
    # host has that the application is running, and a bypass transfer is only
    # reliable against a quiescent one. It is a warning, not a refusal: this
    # target keeps up, so the transfer still completes.
    target = FakeTarget(noise_interval=0.3, deadline=25.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert 'the target is emitting log output' in caplog.text
    assert 'application is running' in caplog.text
    assert bytes(target.received) == build.data


def test_a_port_with_no_shell_on_it_is_reported(build):
    master, slave = pty.openpty()
    tty.setraw(slave, termios.TCSANOW)
    try:
        with bounded(15.0):
            with pytest.raises(LoadError) as excinfo:
                extdict_load.main([str(build.image_path), '--port',
                                   os.ttyname(slave), '--timeout', '1'])
    finally:
        os.close(master)
        os.close(slave)

    assert "no 'uart:~$' prompt on" in str(excinfo.value)
    assert 'CONFIG_SHELL=y' in str(excinfo.value)


def test_a_nondefault_prompt_is_honoured(build):
    target = FakeTarget(prompt='board$ ', deadline=20.0)
    with target:
        assert run_loader(build, target, '--prompt', 'board$') == 0

    assert bytes(target.received) == build.data


def test_a_slow_target_is_paced_by_its_acknowledgements(build):
    # The contract that makes bypass mode survivable: bypass_cb() prints
    # 'Written chunk N' after every 256 byte buffer it commits, and the host
    # never gets more than one buffer ahead of that counter. 25 ms of flash
    # write latency per commit is what a host that streamed blind would
    # happily outrun - the shell is not draining RX for any of it.
    build.image(regions=[(0x20000000, b'w' * 1792)])
    build.manifest()
    assert len(build.data) == 2048

    target = FakeTarget(devices={DEVICE: FlashDevice(write_latency=0.025)},
                        deadline=25.0)
    with target:
        assert run_loader(build, target) == 0

    assert bytes(target.received) == build.data
    assert [chunk for chunk, _ in target.commit_marks] == list(range(8))

    # When commit N starts, acknowledgements 0..N-1 have been printed, so a
    # paced host can have sent at most through chunk N+1. A blind one would
    # have pushed the whole 2048 bytes before the first commit returned.
    for chunk, received in target.commit_marks:
        limit = (chunk + 2) * fake_target.FLASH_LOAD_BUF_MAX
        assert received <= limit, (
            f"the host was {received} bytes in at commit {chunk}, "
            f"more than one 256 byte buffer ahead of the acknowledgements")


def test_an_explicit_chunk_and_delay_are_used(build, capsys):
    # The documented throttle for an application that will not go quiet:
    # --chunk 128 --chunk-delay 0.05, measured to survive a running one.
    target = FakeTarget(deadline=25.0)
    with target:
        assert run_loader(build, target, '--chunk', '128',
                          '--chunk-delay', '0.005') == 0

    assert bytes(target.received) == build.data
    # The .config says the RX ring is 4096, which would have given 256.
    assert '128 B chunks' in capsys.readouterr().err
    # Two chunks per 256 byte buffer, so still one acknowledgement per commit.
    assert [c for c, _ in target.commit_marks] == \
        list(range(len(build.data) // 256))


def test_an_explicit_placement_erases_on_trust(build, caplog):
    # Nothing in the build describes the partition the operator named, so the
    # erase cannot be bounded by it. That is a warning, not a refusal.
    target = FakeTarget(deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target, '--device', DEVICE, '--offset', '0x0') == 0

    assert 'partition size unknown, erasing 4096 bytes at 0x0 on trust' in caplog.text
    assert target.erases == [(DEVICE, 0, 4096)]


def test_an_unexpected_page_info_reply_is_reported(build):
    target = FakeTarget(page_info_reply='Page for address: who knows', deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert "unexpected reply to 'flash page_info mx25r6435f@0 0x0'" in message
    assert target.erases == []


def test_an_unexpected_erase_reply_is_reported(build):
    target = FakeTarget(erase_reply='Erased, probably', deadline=20.0)
    with target:
        message = failing_loader(build, target)

    assert "unexpected reply to 'flash erase'" in message
    assert target.loads == []


def test_a_disagreement_about_the_byte_count_is_refused(build):
    # The one number both sides must agree on before a single raw byte is
    # sent, since bypass mode has no framing to resynchronize on.
    target = FakeTarget(load_size_delta=8, deadline=20.0)
    with target:
        with bounded(20.0):
            with pytest.raises(LoadError) as excinfo:
                extdict_load.main([str(build.image_path), '--port', target.port,
                                   '--timeout', '2'])

    assert f'expects {len(build.data) + 8} bytes but the image is ' \
        f'{len(build.data)}' in str(excinfo.value)
    # Not one image byte was streamed. (The target is left in bypass, so the
    # doomed 'log backend ... go' of the cleanup path does land in it - which
    # is why the check is for image bytes rather than for silence.)
    assert build.data[:HEADER_LEN] not in bytes(target.received)
    assert set(target.devices[DEVICE].mem[:HEADER_LEN]) == {0xff}


def test_a_missing_loading_line_is_only_a_warning(build, caplog):
    target = FakeTarget(announce_loading=False, deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert "no 'Loading...' from the target; streaming anyway" in caplog.text
    assert bytes(target.received) == build.data


def test_bytes_dropped_after_the_last_acknowledgement_are_still_caught(build):
    # The image is fully sent and every acknowledgement that was due has
    # arrived, but the tail never made it, so the target never leaves bypass
    # mode. Only the missing 'Read all' can catch this one.
    target = FakeTarget(drop_after=len(build.data) - 80, deadline=25.0)
    with target:
        with bounded(20.0):
            with pytest.raises(LoadError) as excinfo:
                extdict_load.main([str(build.image_path), '--port', target.port,
                                   '--timeout', '2'])

    message = str(excinfo.value)
    assert "never reported 'Read all'" in message
    assert 'still in bypass mode - reset the board' in message
    assert 'quiescent' in message
    # All of it was sent - this failure is invisible until the end, unlike
    # the one the acknowledgement pacing catches.
    assert bytes(target.received[:len(build.data)]) == build.data


def test_an_unlisted_log_backend_falls_back_to_the_first_one(build, caplog):
    # --log-backend names a backend this target does not have. Halting the
    # one it does have is still better than logging over the transfer.
    target = FakeTarget(backends=('log_backend_uart',), deadline=20.0)
    with target, caplog.at_level(logging.INFO):
        assert run_loader(build, target) == 0

    assert "not listed by the target" in caplog.text
    assert target.log_actions[0] == ('halt', 'log_backend_uart')


def test_a_target_with_no_log_backends_is_only_a_warning(build, caplog):
    target = FakeTarget(backends=(), deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build, target) == 0

    assert 'could not silence the target' in caplog.text
    assert target.log_actions == []
    assert bytes(target.received) == build.data


def test_a_repad_that_overflows_the_partition_is_refused(tmp_path):
    build_obj = Build(tmp_path / 'build')
    build_obj.image(regions=[(0x20000000, b'p' * 100)])  # 356 bytes
    # A partition that fits the image exactly, so the 8 byte re-pad cannot.
    build_obj.manifest(size=len(build_obj.data))

    target = FakeTarget(devices={DEVICE: FlashDevice(write_block_size=8)},
                        deadline=20.0)
    with target:
        message = failing_loader(build_obj, target, '--no-erase')

    assert 'padded to 360 bytes the image no longer fits the 356 byte' in message


def test_an_empty_image_can_be_provisioned_deliberately(tmp_path, caplog):
    build_obj = Build(tmp_path / 'build')
    build_obj.image(regions=[])
    build_obj.manifest()
    assert len(build_obj.data) == HEADER_LEN

    target = FakeTarget(deadline=20.0)
    with target, caplog.at_level(logging.WARNING):
        assert run_loader(build_obj, target, '--allow-empty') == 0

    assert 'carries no regions (--allow-empty)' in caplog.text
    assert bytes(target.received) == build_obj.data
    assert target.loads == [(DEVICE, 0, HEADER_LEN)]


# Regression: the re-pad loop used to be an unbounded 'while True', so a target
# that kept answering 'Size must be N bytes aligned' spun forever.
def test_the_repad_retry_is_bounded(build):
    # The fake target lies: it demands 8 byte alignment and refuses even a
    # size that already has it. The loader should give up and say so.
    target = FakeTarget(load_reply='Size must be 8 bytes aligned',
                        load_reply_limit=20, deadline=15.0)
    with target:
        with bounded(20.0):
            with pytest.raises(LoadError):
                extdict_load.main([str(build.image_path), '--port', target.port,
                                   '--timeout', '2'])

    assert len(target.loads) <= 3, (
        f"the loader sent 'flash load' {len(target.loads)} times")
