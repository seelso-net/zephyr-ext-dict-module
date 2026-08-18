#!/usr/bin/env python3
#
# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
#
# SPDX-License-Identifier: MIT OR Apache-2.0

"""
extdict dictionary provisioner.

Writes log_dict.bin into the target's dictionary partition over the Zephyr
shell, using the stock 'flash' commands from drivers/flash/flash_shell.c:

    flash page_info <dev> <off>          probe the erase geometry
    flash erase <dev> <off> <size>       erase the pages the image lands in
    flash load <dev> <off> <size>        put the shell into bypass mode and
                                         stream <size> raw bytes at it
    flash read <dev> <off> 64            read the header back

That path needs nothing but a flash driver for the chip and a serial console:
no debugger, no memory-mapped external flash, no vendor programming tool. It
is the portable alternative to 'west flash --hex-file extdict_merged.hex',
which only works where the runner can reach external flash (today: the Nordic
runners' --ext-mem-config-file, and the QSPI window at 0x10000000 on the
nRF5340 DK).

Target requirements: CONFIG_SHELL=y and CONFIG_FLASH_SHELL=y (which depends
on CONFIG_FLASH_PAGE_LAYOUT). In a build that also has CONFIG_LOG_EXTDICT=y,
CONFIG_SHELL_LOG_BACKEND must be =n: it 'select LOG_OUTPUT', and
LOG_FMT_SECTION_STRIP 'depends on !LOG_OUTPUT', so leaving it at its
'default y if LOG' silently turns the strip off and there is nothing worth
provisioning. This script refuses an image with no regions for exactly that
reason. See samples/extdict_blinky/provision.conf for a worked overlay.

Requires pyserial.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import struct
import sys
import time

try:
    import serial
except ImportError:  # pragma: no cover - environment problem, not a code path
    print("extdict_load: error: pyserial is required "
          "(pip install pyserial)", file=sys.stderr)
    sys.exit(1)

# Image constants - keep in sync with extdictgen.py and doc/format.md.
MAGIC = b'ZXD1'
VERSION = 1
HEADER_LEN = 64
# magic, version, header_len, flags, build_id, payload_crc32, payload_len,
# region_count, reserved0, build_str, reserved1. Only the header is parsed
# here; the loader reports identity, it does not re-validate the payload
# (extdictgen.py --dump / --verify-image do that).
HDR_FMT = '4sHHIQIIB3s24s8s'
FLAG_BIG_ENDIAN = 0x1

# 0xff is the erased state of NOR flash, so padding reads back the same
# whether it was written or merely erased.
PAD_BYTE = b'\xff'

DEFAULT_BAUD = 115200
DEFAULT_PROMPT = 'uart:~$'
DEFAULT_TIMEOUT = 10.0
DEFAULT_ALIGN = 4

# Chunk sizing. The shell's UART backend buffers RX in a ring of
# CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE bytes and uart_rx_handle()
# THROWS AWAY anything that does not fit ("No space in the ring buffer -
# consume byte.", shell_uart.c:146). The shell thread stops draining that ring
# while bypass_cb() sits in flash_write(), which it calls inline for every
# full 256-byte load buffer. Bypass mode has no acknowledgement and no
# retransmit, so a dropped byte is a silently corrupt dictionary - and with
# CONFIG_SHELL_LOG_BACKEND=n (which the strip requires) even the driver's
# "RX ring buffer full." warning is invisible.
#
# So keep well under one ring in flight. The ring size is read from the
# build's .config when it can be found; 64 is the Kconfig default and is
# deliberately pessimistic. samples/extdict_blinky/provision.conf raises it
# to 4096, which lifts the chunk to the MAX_CHUNK cap.
KCONFIG_RX_RING = 'CONFIG_SHELL_BACKEND_SERIAL_RX_RING_BUFFER_SIZE'
DEFAULT_RX_RING = 64
MIN_CHUNK = 32
#: FLASH_LOAD_BUF_MAX in zephyr/drivers/flash/flash_shell.c - the target
#: commits and acknowledges one buffer of this size at a time.
FLASH_LOAD_BUF = 256
#: How long to wait for a single 'Written chunk' acknowledgement.
ACK_TIMEOUT = 5.0
#: How many times to re-pad after the target rejects the image alignment.
MAX_ALIGN_RETRIES = 2
MAX_CHUNK = 1024
DEFAULT_CHUNK_DELAY = 0.002

# Bytes read back per 'flash read' command in --verify-full. Each 16 bytes
# cost ~78 characters of console output, so this is ~2.5 KiB per command.
VERIFY_READ_BLOCK = 512

# Erase is by far the slowest operation; a 64 KiB block erase is specified in
# hundreds of milliseconds typical but seconds worst case on some NOR parts.
ERASE_SECONDS_PER_64K = 5.0

logger = logging.getLogger('extdict_load')

# Zephyr's shell wraps errors and warnings in VT100 colors
# (CONFIG_SHELL_VT100_COLORS, default y) and moves the cursor around while
# echoing. None of that is part of the text we match on.
ANSI_RE = re.compile(r'\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[78=>DEHMc])')


class LoadError(Exception):
    """Fatal, user-facing provisioning error."""


# --------------------------------------------------------------- arguments

def auto_int(text):
    """argparse type accepting decimal, 0x..., 0o... and 0b... integers."""
    try:
        return int(text, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not an integer") from None


def positive_float(text):
    """argparse type for a strictly positive number of seconds."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a number") from None

    if value <= 0.0:
        raise argparse.ArgumentTypeError("must be greater than 0")

    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Provision an extdict dictionary image into a target's "
                    "dictionary partition over the Zephyr shell.")

    parser.add_argument('image', metavar='IMAGE',
                        help="dictionary image to write (build/zephyr/log_dict.bin)")
    parser.add_argument('--port', required=True, metavar='DEV',
                        help="serial port the target shell is on, e.g. /dev/ttyACM1")
    parser.add_argument('--baud', type=int, default=DEFAULT_BAUD, metavar='RATE',
                        help=f"serial baud rate (default: {DEFAULT_BAUD})")
    parser.add_argument('--device', metavar='NAME',
                        help="flash device name as the target shell knows it, e.g. "
                             "'mx25r6435f@0' (default: from log_dict.json or the "
                             "build's devicetree)")
    parser.add_argument('--offset', type=auto_int, metavar='OFF',
                        help="offset of the dictionary partition within that device "
                             "(default: from log_dict.json or the build's devicetree)")
    parser.add_argument('--build-dir', metavar='DIR',
                        help="build directory to read log_dict.json, the devicetree "
                             "and .config from (default: the image's parent directory)")
    parser.add_argument('--align', type=auto_int, default=DEFAULT_ALIGN, metavar='N',
                        help="pad the image with 0xff up to a multiple of N bytes; "
                             "'flash load' rejects a size that is not a multiple of "
                             f"the device's write-block size (default: {DEFAULT_ALIGN}; "
                             "the target's real value is adopted automatically when it "
                             "turns out to be larger)")
    parser.add_argument('--chunk', type=auto_int, metavar='N',
                        help=f"bytes per write while streaming (default: "
                             f"{FLASH_LOAD_BUF}, the target's flash-load buffer, so "
                             "each chunk draws exactly one acknowledgement)")
    parser.add_argument('--chunk-delay', type=float, default=DEFAULT_CHUNK_DELAY,
                        metavar='S',
                        help="pause after each chunk in seconds "
                             f"(default: {DEFAULT_CHUNK_DELAY})")
    parser.add_argument('--prompt', default=DEFAULT_PROMPT, metavar='STR',
                        help=f"target shell prompt (default: '{DEFAULT_PROMPT}')")
    parser.add_argument('--timeout', type=positive_float, default=DEFAULT_TIMEOUT,
                        metavar='S',
                        help="seconds to wait for any single shell response "
                             f"(default: {DEFAULT_TIMEOUT})")
    parser.add_argument('--no-quiet', action='store_true',
                        help="do not halt the target's log backend during the "
                             "transfer (halting avoids the uart_poll_out vs "
                             "interrupt-driven-shell conflict; needs CONFIG_LOG_CMDS=y)")
    parser.add_argument('--log-backend', metavar='NAME', default='log_backend_extdict',
                        help="log backend to halt for the transfer "
                             "(default: log_backend_extdict)")
    parser.add_argument('--no-erase', action='store_true',
                        help="do not erase before writing (the partition must already "
                             "be erased)")
    parser.add_argument('--erase-size', type=auto_int, metavar='BYTES',
                        help="erase exactly this many bytes instead of the range "
                             "'flash page_info' reports")
    parser.add_argument('--no-verify', action='store_true',
                        help="do not read the header back after writing")
    parser.add_argument('--verify-full', action='store_true',
                        help="read the whole image back and compare it byte for byte "
                             "instead of only the 64 byte header")
    parser.add_argument('--allow-empty', action='store_true',
                        help="provision an image that carries no regions (normally a "
                             "sign that the format strings were never stripped)")
    parser.add_argument('-v', '--verbose', action='store_true',
                        help="print every shell command and its reply")

    args = parser.parse_args(argv)

    if args.align < 1:
        parser.error("--align must be at least 1")
    if args.chunk is not None and args.chunk < 1:
        parser.error("--chunk must be at least 1")
    if args.chunk_delay < 0.0:
        parser.error("--chunk-delay cannot be negative")
    if args.no_verify and args.verify_full:
        parser.error("--no-verify and --verify-full are mutually exclusive")
    if args.no_erase and args.erase_size is not None:
        parser.error("--no-erase and --erase-size are mutually exclusive")
    if args.offset is not None and args.offset < 0:
        parser.error("--offset cannot be negative")

    return args


# ------------------------------------------------------------------- image

class Image:
    """The bytes to provision, plus the header fields worth reporting."""

    def __init__(self, path, data):
        self.path = path
        self.data = data
        self.body_len = len(data)
        self.build_id = 0
        self.build_str = ''
        self.payload_len = 0
        self.region_count = 0
        self.big_endian = False

    @property
    def pad_len(self):
        return len(self.data) - self.body_len

    def pad(self, align):
        """Pad with 0xff up to a multiple of align bytes.

        Safe by construction: readers locate every meaningful byte through the
        region table's file_off/len and payload_crc32 covers the region
        payloads only, so trailing bytes change nothing (doc/format.md,
        "Padding"). extdictgen.py --pad-to does the same thing at build time.
        """
        self.data += PAD_BYTE * (-len(self.data) % align)


def read_image(path):
    """Read an image file and parse enough of its header to sanity-check it."""
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError as err:
        raise LoadError(f"cannot read image '{path}': {err}") from None

    image = Image(path, data)

    if len(data) < HEADER_LEN:
        raise LoadError(f"'{path}' is only {len(data)} bytes, too short for an "
                        f"extdict header ({HEADER_LEN} bytes)")

    if data[:4] != MAGIC:
        raise LoadError(f"'{path}' does not start with the {MAGIC.decode()} magic "
                        f"(found {data[:4]!r}); is this a log_dict.bin?")

    # The endianness flag lives in a field whose own endianness it describes,
    # so probe with the fixed version/header_len fields instead.
    for endian in ('<', '>'):
        version, header_len = struct.unpack_from(endian + 'HH', data, 4)
        if version == VERSION and header_len == HEADER_LEN:
            break
    else:
        raise LoadError(f"'{path}' is not an extdict v1 image "
                        "(unrecognized version/header_len)")

    (_, _, _, flags, image.build_id, _, image.payload_len,
     image.region_count, _, raw_str, _) = struct.unpack_from(endian + HDR_FMT, data, 0)

    image.big_endian = bool(flags & FLAG_BIG_ENDIAN)
    image.build_str = raw_str.split(b'\x00', 1)[0].decode('utf-8', errors='replace')

    return image


# -------------------------------------------------------------- devicetree

class DtNode:
    """One devicetree node from a build's zephyr.dts."""

    def __init__(self, name, parent):
        self.name = name
        self.parent = parent
        self.labels = []
        self.props = {}
        self.children = []

    @property
    def path(self):
        if self.parent is None:
            return self.name
        parent = self.parent.path
        return (parent if parent.endswith('/') else parent + '/') + self.name

    def prop_cells(self, name):
        """Integer cells of a property written as one or more <...> groups."""
        raw = self.props.get(name)
        if raw is None:
            return None

        cells = []
        for group in re.findall(r'<([^>]*)>', raw):
            for token in group.split():
                try:
                    cells.append(int(token, 0))
                except ValueError:
                    # A phandle (&label) or a label reference: not a plain
                    # cell, so the property is not something this parser can
                    # reduce to numbers.
                    return None
        return cells

    def prop_strings(self, name):
        """String-list value of a property, e.g. compatible or status."""
        raw = self.props.get(name)
        if raw is None:
            return []
        return re.findall(r'"([^"]*)"', raw)

    def prop_int(self, name, default=None):
        cells = self.prop_cells(name)
        if not cells:
            return default
        return cells[0]

    def is_disabled(self):
        status = self.prop_strings('status')
        return bool(status) and status[0] == 'disabled'


_NODE_HEADER_RE = re.compile(r'^\s*((?:[A-Za-z_][\w-]*\s*:\s*)+)?([^\s:]+)\s*$')


def parse_dts(text):
    """Parse a build's zephyr.dts into a DtNode tree.

    Deliberately small: zephyr.dts is generated, so it is regular. Anything
    unexpected is left for the caller to reject loudly rather than guessed at.
    """
    root = None
    stack = []
    seg = []
    i = 0
    n = len(text)

    while i < n:
        c = text[i]

        if c == '/' and text.startswith('/*', i):
            end = text.find('*/', i + 2)
            i = n if end < 0 else end + 2
            seg.append(' ')
            continue

        if c == '/' and text.startswith('//', i):
            end = text.find('\n', i)
            i = n if end < 0 else end
            continue

        if c == '"':
            end = i + 1
            while end < n and text[end] != '"':
                end += 2 if text[end] == '\\' else 1
            end = min(end + 1, n)
            seg.append(text[i:end])
            i = end
            continue

        if c == '{':
            header = ''.join(seg).strip()
            match = _NODE_HEADER_RE.match(header)
            if match is None:
                raise LoadError(f"cannot parse devicetree node header '{header}'")
            node = DtNode(match.group(2), stack[-1] if stack else None)
            node.labels = re.findall(r'([A-Za-z_][\w-]*)\s*:', match.group(1) or '')
            if stack:
                stack[-1].children.append(node)
            elif root is None:
                root = node
            stack.append(node)
            seg = []
            i += 1
            continue

        if c == '}':
            if not stack:
                raise LoadError("unbalanced '}' in the devicetree")
            stack.pop()
            seg = []
            i += 1
            continue

        if c == ';':
            statement = ''.join(seg).strip()
            if statement and stack:
                name, _, value = statement.partition('=')
                stack[-1].props[name.strip()] = value.strip()
            seg = []
            i += 1
            continue

        seg.append(c)
        i += 1

    if root is None:
        raise LoadError("no root node found in the devicetree")

    return root


def find_by_label(node, label):
    """Depth-first search for the node carrying a given devicetree label."""
    if label in node.labels:
        return node
    for child in node.children:
        found = find_by_label(child, label)
        if found is not None:
            return found
    return None


def combine_cells(cells, count):
    """Fold `count` devicetree cells into one integer, most significant first."""
    value = 0
    for cell in cells[:count]:
        value = (value << 32) | cell
    return value


HOW_TO_FIND = (
    "Pass them explicitly instead:\n"
    "  --device <flash device name> --offset <partition offset>\n"
    "On the target shell, 'flash partitions' prints every fixed partition with "
    "its offset and 'device list' (CONFIG_DEVICE_SHELL=y) prints the device "
    "names the 'flash' commands accept.")


def resolve_from_dts(path, want_device, want_offset):
    """Work out the flash device name and partition offset from a zephyr.dts.

    Mirrors what the firmware does: DT_MTD_FROM_FIXED_PARTITION() walks from
    the partition to the node that owns the fixed-partitions node, hopping one
    more level up when that node is a 'soc-nv-flash' (the flash controller is
    the device, the soc-nv-flash node is not). The shell device name is
    DEVICE_DT_NAME(), i.e. the node's 'label' property when it has one and
    otherwise its full 'name@unit-address'.
    """
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError as err:
        raise LoadError(f"cannot read '{path}': {err}\n{HOW_TO_FIND}") from None

    root = parse_dts(text)

    part = find_by_label(root, 'log_dict_partition')
    if part is None:
        raise LoadError(f"no node labelled 'log_dict_partition' in '{path}'.\n"
                        f"The build has no dictionary partition, or this is the "
                        f"wrong build directory.\n{HOW_TO_FIND}")

    parent = part.parent
    if parent is None or 'fixed-partitions' not in parent.prop_strings('compatible'):
        raise LoadError(
            f"'{part.path}' is not a child of a 'fixed-partitions' node.\n"
            f"Nested partitions and 'zephyr,mapped-partition' nodes are not "
            f"supported here.\n{HOW_TO_FIND}")

    reg = part.prop_cells('reg')
    addr_cells = parent.prop_int('#address-cells', 1)
    size_cells = parent.prop_int('#size-cells', 1)
    if not reg or len(reg) < addr_cells + size_cells:
        raise LoadError(f"cannot read a reg offset/size from '{part.path}'.\n{HOW_TO_FIND}")

    offset = combine_cells(reg, addr_cells)
    size = combine_cells(reg[addr_cells:], size_cells)

    mtd = parent.parent
    if mtd is not None and 'soc-nv-flash' in mtd.prop_strings('compatible'):
        mtd = mtd.parent

    if mtd is None or mtd.parent is None:
        raise LoadError(f"cannot find the flash device that owns '{part.path}'.\n"
                        f"{HOW_TO_FIND}")

    if mtd.is_disabled():
        raise LoadError(f"the flash device '{mtd.path}' holding the dictionary "
                        f"partition is disabled in this build; the target has no "
                        f"driver for it.\n{HOW_TO_FIND}")

    labels = mtd.prop_strings('label')
    device = labels[0] if labels else mtd.name

    # shell_device_get_binding() tries device_get_binding() first and then,
    # with CONFIG_DEVICE_DT_METADATA=y, device_get_by_dt_nodelabel(). So the
    # node labels are usable fallbacks when the primary name does not resolve.
    names = [device] + [label for label in mtd.labels if label != device]

    logger.info("devicetree: %s -> device '%s', offset 0x%x, size %d bytes",
                part.path, device, offset, size)

    if want_device is not None and want_device not in names:
        logger.warning("--device '%s' differs from the devicetree's '%s'",
                       want_device, device)
    if want_offset is not None and want_offset != offset:
        logger.warning("--offset 0x%x differs from the devicetree's 0x%x",
                       want_offset, offset)

    return names, offset, size


def find_build_file(build_dir, name):
    """Look for a build artefact under <dir>/zephyr/ and <dir>/.

    Accepts both --build-dir build and --build-dir build/zephyr, and the
    sysbuild layout build/<image>/zephyr.
    """
    for candidate in (os.path.join(build_dir, 'zephyr', name),
                      os.path.join(build_dir, name)):
        if os.path.isfile(candidate):
            return candidate
    return None


def read_kconfig(path):
    """Read a .config into a dict; absent symbols simply do not appear."""
    config = {}
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                match = re.match(r'\s*(CONFIG_\w+)=(.*)', line)
                if match:
                    config[match.group(1)] = match.group(2).strip()
    except OSError as err:
        logger.info("cannot read '%s': %s", path, err)
    return config


def check_kconfig(path, config):
    """Warn about the build settings that make provisioning pointless."""
    if config.get('CONFIG_SHELL') != 'y':
        logger.warning("%s has no CONFIG_SHELL=y - if this is the firmware on the "
                       "target it cannot be provisioned this way", path)
    elif config.get('CONFIG_FLASH_SHELL') != 'y':
        logger.warning("%s has no CONFIG_FLASH_SHELL=y - the target will not know "
                       "the 'flash' commands", path)

    if config.get('CONFIG_LOG_EXTDICT') != 'y':
        return

    if config.get('CONFIG_SHELL_LOG_BACKEND') == 'y':
        logger.warning("%s has CONFIG_SHELL_LOG_BACKEND=y: it selects LOG_OUTPUT and "
                       "LOG_FMT_SECTION_STRIP depends on !LOG_OUTPUT, so this build "
                       "still carries all of its format strings. Set "
                       "CONFIG_SHELL_LOG_BACKEND=n and rebuild", path)
    elif config.get('CONFIG_LOG_FMT_SECTION_STRIP') != 'y':
        logger.warning("%s has no CONFIG_LOG_FMT_SECTION_STRIP=y: the format strings "
                       "were not stripped from this build (unsupported target, or a "
                       "backend selected LOG_OUTPUT)", path)


def read_manifest(build_dir, data):
    """Load log_dict.json if it is next to the image, and sanity-check it.

    Returns the parsed manifest, or None when there is none to use. A manifest
    that does not describe this image is reported and ignored rather than
    trusted, since a stale pairing would place the bytes somewhere arbitrary.
    """
    path = find_build_file(build_dir, 'log_dict.json')
    if path is None:
        return None

    try:
        with open(path) as f:
            manifest = json.load(f)
    except (OSError, ValueError) as err:
        logger.warning("ignoring '%s': %s", path, err)
        return None

    if manifest.get('manifest_version') != 1:
        logger.warning("ignoring '%s': unsupported manifest_version %r",
                       path, manifest.get('manifest_version'))
        return None

    img = manifest.get('image') or {}
    if img.get('size') is not None and img['size'] != len(data):
        logger.warning("ignoring '%s': it describes a %s byte image but this one "
                       "is %d bytes - are they from the same build?",
                       path, img['size'], len(data))
        return None

    digest = img.get('sha256')
    if digest and hashlib.sha256(data).hexdigest() != digest:
        logger.warning("ignoring '%s': sha256 does not match this image", path)
        return None

    return manifest


def resolve_chunk(config, requested):
    """Decide how many bytes may be in flight at once.

    uart_rx_handle() throws away whatever does not fit the shell's RX ring
    while the shell thread is busy inside flash_write(), and bypass mode has
    no retransmit, so the safe amount in flight is well under one ring. The
    build's own .config knows that size; without it, assume the Kconfig
    default of 64 and stay pessimistic.
    """
    if requested is not None:
        return requested

    if (config.get('CONFIG_SHELL_BACKEND_SERIAL_API_INTERRUPT_DRIVEN') != 'y' and
            config.get('CONFIG_SHELL_BACKEND_SERIAL_API_POLLING') != 'y'):
        # KCONFIG_RX_RING depends on those two symbols; with the async API in
        # play its value says nothing about how much the backend can absorb.
        if config:
            logger.info("the target's shell backend is neither interrupt-driven nor "
                        "polling, keeping the conservative %d byte chunk", MIN_CHUNK)
        return MIN_CHUNK

    # int(x, 0) needs a string; DEFAULT_RX_RING is an int, so passing it as the
    # dict default raised TypeError (which the old handler did not catch) for any
    # .config that selects the interrupt-driven backend without naming the ring.
    raw = config.get(KCONFIG_RX_RING)
    try:
        ring = DEFAULT_RX_RING if raw is None else int(raw, 0)
    except (TypeError, ValueError):
        ring = DEFAULT_RX_RING

    # One flash-load buffer per chunk, so every chunk draws exactly one
    # "Written chunk" acknowledgement and the transfer paces itself. Sending
    # more per chunk buys nothing: the target commits in FLASH_LOAD_BUF units
    # regardless, and a bigger chunk only lets the host get further ahead of
    # a shell that is not draining RX during the flash write.
    chunk = min(FLASH_LOAD_BUF, max(MIN_CHUNK, ring // 2))
    logger.info("%s is %d, streaming in %d byte ack-paced chunks",
                KCONFIG_RX_RING, ring, chunk)

    return chunk


def resolve_target(args, image):
    """Settle on (names, offset, partition_size, chunk).

    names is an ordered list of device names to try; only the target can say
    which one its shell answers to. partition_size is None when nothing in the
    build describes it.
    """
    build_dir = args.build_dir or os.path.dirname(os.path.abspath(args.image))

    config = {}
    config_path = find_build_file(build_dir, '.config')
    if config_path is not None:
        config = read_kconfig(config_path)
        check_kconfig(config_path, config)
    else:
        logger.info("no .config under '%s', skipping the build sanity checks", build_dir)

    chunk = resolve_chunk(config, args.chunk)

    if args.device is not None and args.offset is not None:
        return [args.device], args.offset, None, chunk

    names = []
    offset = args.offset
    size = None

    # log_dict.json is written by the same run of extdictgen.py that produced
    # this image, so it is authoritative and cheaper than parsing the
    # devicetree. Fall through to the DTS when it is absent (older builds, or
    # an image carried around without its manifest).
    # resolve_target() runs before the image is padded, so image.data is
    # still exactly the bytes extdictgen.py hashed into the manifest.
    manifest = read_manifest(build_dir, image.data)
    if manifest is not None:
        place = manifest.get('placement') or {}
        if place.get('partition_device'):
            names.append(place['partition_device'])
        if offset is None and place.get('partition_offset') is not None:
            offset = int(place['partition_offset'], 0)
            if place.get('partition_size') is not None:
                size = int(place['partition_size'], 0)
        logger.info("log_dict.json: device %r, offset %r",
                    place.get('partition_device'), place.get('partition_offset'))

    # The devicetree is consulted even when the manifest answered: it resolves
    # the 'soc-nv-flash' hop and the 'label' property that the manifest's
    # path-derived device name does not, and it contributes the node labels.
    dts_path = find_build_file(build_dir, 'zephyr.dts')
    if dts_path is not None:
        try:
            dts_names, dts_offset, dts_size = resolve_from_dts(dts_path, args.device,
                                                               args.offset)
            names = dts_names + [n for n in names if n not in dts_names]
            if offset is None:
                offset, size = dts_offset, dts_size
            elif offset == dts_offset and size is None:
                size = dts_size
            elif offset != dts_offset:
                logger.warning("the devicetree puts the partition at 0x%x, not 0x%x",
                               dts_offset, offset)
        except LoadError as err:
            if not names or offset is None:
                raise
            logger.warning("%s Using log_dict.json instead.", err)
    elif offset is None:
        raise LoadError(
            f"no log_dict.json or zephyr.dts under '{build_dir}', so the flash "
            f"device and partition offset cannot be worked out.\n{HOW_TO_FIND}")

    if args.device is not None:
        names = [args.device]

    if args.offset is not None:
        offset = args.offset
        # The size came from the partition the build describes; an overridden
        # offset no longer necessarily points at it.
        size = None

    if not names or offset is None:
        raise LoadError("the flash device name and the partition offset could not "
                        f"both be determined from '{build_dir}'.\n{HOW_TO_FIND}")

    return names, offset, size, chunk


# ------------------------------------------------------------------- shell

def clean_text(raw):
    """Strip VT100 sequences and normalize line endings for matching."""
    text = ANSI_RE.sub('', raw)
    return text.replace('\r\n', '\n').replace('\r', '\n')


class ShellSession:
    """A line-oriented conversation with a Zephyr shell over a serial port."""

    #: Silence that means the target has finished talking.
    QUIET = 0.05

    def __init__(self, port, baud, prompt, timeout):
        self.prompt = prompt
        self.timeout = timeout
        self.text = ''
        self._pending = b''

        try:
            self.ser = serial.Serial(port=port, baudrate=baud, timeout=0.05,
                                     write_timeout=max(timeout, 5.0), exclusive=True)
        except (serial.SerialException, ValueError, OSError) as err:
            raise LoadError(
                f"cannot open {port}: {err}\n"
                "Check the port name, that you have permission to open it (the "
                "'dialout' group on most Linux distributions), and that no terminal "
                "emulator is holding it open.") from None

    def close(self):
        try:
            self.ser.close()
        except Exception:  # pragma: no cover - nothing useful to do on close
            pass

    # -- receiving ---------------------------------------------------------

    def pump(self, block=True):
        """Move whatever has arrived into self.text. Returns bytes consumed.

        block=False returns immediately when nothing is waiting, which is what
        the streaming loop needs: read() would otherwise stall for a whole
        serial timeout per chunk.
        """
        try:
            waiting = self.ser.in_waiting
            if not waiting and not block:
                return 0
            data = self.ser.read(max(waiting, 1))
        except (serial.SerialException, OSError) as err:
            raise LoadError(f"serial read failed: {err}") from None

        if not data:
            return 0

        self._pending += data

        # Hold back a trailing escape sequence that has not arrived in full,
        # so it is stripped as a unit rather than leaking its tail into the
        # matched text. A sequence that is already complete must NOT be held:
        # the prompt follows the colour reset of an error line by only a few
        # bytes, and holding those back would wait for data that never comes.
        cut = len(self._pending)
        esc = self._pending.rfind(b'\x1b')
        if esc >= 0:
            tail = self._pending[esc:].decode('latin-1')
            if not ANSI_RE.match(tail) and len(tail) < 16:
                cut = esc

        chunk, self._pending = self._pending[:cut], self._pending[cut:]
        # latin-1 never raises and keeps a byte a character, which is what the
        # ASCII patterns below want.
        self.text += clean_text(chunk.decode('latin-1'))

        return len(data)

    def reset(self):
        """Forget everything received so far and start a fresh exchange."""
        self.ser.reset_input_buffer()
        self.text = ''
        self._pending = b''

    def expect(self, patterns, timeout=None, what='a reply'):
        """Wait until one of the regexes matches; returns (index, match)."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)

        while True:
            for index, pattern in enumerate(patterns):
                match = pattern.search(self.text)
                if match:
                    return index, match

            if time.monotonic() >= deadline:
                raise LoadError(f"timed out waiting for {what}.\n"
                                f"Last output from the target:\n{self.tail()}")

            self.pump()

    def wait_prompt(self, timeout=None):
        """Wait for the prompt, then for the target to fall silent."""
        pattern = re.compile(re.escape(self.prompt))
        self.expect([pattern], timeout=timeout, what=f"the '{self.prompt}' prompt")

        # A deferred log line can land after the prompt and make the shell
        # reprint it, so settle on the last one.
        idle = time.monotonic() + self.QUIET
        while time.monotonic() < idle:
            if self.pump(block=False):
                idle = time.monotonic() + self.QUIET
            else:
                time.sleep(0.005)

        return self.text[:self.text.rfind(self.prompt)]

    def tail(self, lines=12):
        """The last few lines received, for error messages."""
        text = self.text.strip('\n')
        if not text:
            return '  (nothing)'
        return '\n'.join('  ' + line for line in text.split('\n')[-lines:])

    # -- sending -----------------------------------------------------------

    def send_line(self, line):
        logger.info("-> %s", line)
        try:
            # A bare '\n' is enough: process_nl() executes on the first of
            # '\r'/'\n' and treats a repeat of the same character the same
            # way, so a single newline never leaves a stray empty command.
            self.ser.write(line.encode('ascii') + b'\n')
            self.ser.flush()
        except (serial.SerialException, OSError) as err:
            raise LoadError(f"serial write failed: {err}") from None

    def command(self, line, timeout=None):
        """Run one command and return its output, echo and prompt removed."""
        self.reset()
        self.send_line(line)
        out = self.wait_prompt(timeout=timeout)

        echo = out.find(line)
        if echo >= 0:
            out = out[echo + len(line):]

        out = out.strip('\n')
        if out:
            logger.info("<- %s", out.replace('\n', '\n<- '))

        return out

    def sync(self):
        """Confirm there is a shell on the other end of the port."""
        self.reset()
        self.send_line('')
        try:
            self.wait_prompt(timeout=min(self.timeout, 3.0))
        except LoadError:
            raise LoadError(
                f"no '{self.prompt}' prompt on {self.ser.port} within "
                f"{min(self.timeout, 3.0):g} s.\n"
                "Check that this is the console the shell is on (on the nRF5340 DK "
                "the application core is VCOM1, /dev/ttyACM1), that the baud rate is "
                "right, and that the firmware has CONFIG_SHELL=y. If the target's "
                "prompt is not the default, pass --prompt.") from None


# -------------------------------------------------------------- operations

# Every string matched below is quoted from drivers/flash/flash_shell.c.
RE_DEV_NOT_FOUND = re.compile(r'Given flash device was not found')
RE_NO_DEV = re.compile(r'No flash device specified|Default flash driver not ready')
RE_CMD_NOT_FOUND = re.compile(r'command not found|unknown parameter')
RE_PAGE_INFO = re.compile(
    r'Page for address 0x([0-9a-fA-F]+):\s*\n\s*start offset: 0x([0-9a-fA-F]+)\s*\n'
    r'\s*size: (\d+)\s*\n\s*index: (\d+)')
RE_NO_PAGE_INFO = re.compile(r'Could not determine page size')
RE_ERASE_OK = re.compile(r'Erase success\.')
RE_ERASE_FAIL = re.compile(r'Erase Failed, code (-?\d+)\.')
RE_LOAD_SEND = re.compile(r'Send (\d+) bytes to complete flash load command')
RE_LOAD_ALIGN = re.compile(r'Size must be (\d+) bytes aligned')
RE_LOAD_BUF_SMALL = re.compile(r'Size of buffer is too small to be aligned to (\d+)')
RE_LOADING = re.compile(r'Loading\.\.\.')
RE_LOAD_BUSY = re.compile(r'flash load supports setting bypass on a single instance')
RE_LOAD_DONE = re.compile(r'Read all')
RE_WRITE_ERROR = re.compile(r'Write to addr [0-9a-fA-F]+ on dev [^\s]+ ERROR!')
RE_CHUNK = re.compile(r'Written chunk (\d+)')
RE_READ_ERROR = re.compile(r'Read ERROR!')
RE_HEXDUMP = re.compile(r'^([0-9A-Fa-f]{8}):[ \t]+(.*)$', re.MULTILINE)


NEED_FLASH_SHELL = (
    "Build the firmware with CONFIG_SHELL=y and CONFIG_FLASH_SHELL=y (which "
    "depends on CONFIG_FLASH_PAGE_LAYOUT). In a CONFIG_LOG_EXTDICT=y build also "
    "set CONFIG_SHELL_LOG_BACKEND=n, or the format strings are not stripped at "
    "all - see samples/extdict_blinky/provision.conf.")


def check_common_errors(out, device, context):
    """Raise on the flash shell's device/command level complaints."""
    if RE_CMD_NOT_FOUND.search(out):
        raise LoadError(f"the target does not know that command ({context}).\n"
                        f"{NEED_FLASH_SHELL}")

    if RE_DEV_NOT_FOUND.search(out) or RE_NO_DEV.search(out):
        raise LoadError(f"the target has no flash device called '{device}'.\n"
                        f"{HOW_TO_FIND}")


def probe_page(session, device, offset, context):
    """'flash page_info' for one offset.

    Returns (start, size), None when the driver has no page layout, or False
    when the target does not know a device by that name.
    """
    out = session.command(f'flash page_info {device} 0x{offset:x}')

    if RE_CMD_NOT_FOUND.search(out):
        raise LoadError(f"the target does not know '{context}'.\n{NEED_FLASH_SHELL}")

    if RE_DEV_NOT_FOUND.search(out) or RE_NO_DEV.search(out):
        return False

    match = RE_PAGE_INFO.search(out)
    if match:
        return int(match.group(2), 16), int(match.group(3))

    if RE_NO_PAGE_INFO.search(out):
        return None

    raise LoadError(f"unexpected reply to 'flash page_info {device} 0x{offset:x}':\n"
                    f"{session.tail()}")


def pick_device(session, names, offset):
    """Settle on the device name the target actually answers to.

    Doubles as the first real proof that the whole route works, and it runs
    before anything has been erased. shell_device_get_binding() accepts the
    device name and, with CONFIG_DEVICE_DT_METADATA=y, a DT node label, which
    is why more than one candidate can be worth trying.
    """
    for name in names:
        page = probe_page(session, name, offset, 'flash page_info')
        if page is not False:
            if name != names[0]:
                logger.warning("the target does not know '%s'; using '%s'",
                               names[0], name)
            return name, page

    listed = ', '.join(f"'{name}'" for name in names)
    raise LoadError(f"the target has no flash device called {listed}.\n{HOW_TO_FIND}")


def erase_range(session, device, offset, length, partition_size, forced_size, first):
    """Work out and perform the erase the image needs.

    flash_erase() takes the offset and size straight from the command line
    (cmd_erase() does no rounding at all), and drivers reject a range that is
    not aligned to their erase unit - nrf_qspi_nor.c returns -EINVAL unless
    both are a multiple of the 4 KiB sector. So the range is grown to whole
    pages using what 'flash page_info' reports. `first` is the page report
    pick_device() already collected for `offset`.
    """
    if forced_size is not None:
        size = forced_size
    else:
        if not first:
            raise LoadError(
                "the target's flash driver cannot report its page layout, so the "
                "erase range cannot be computed.\n"
                "Pass --erase-size <bytes> if you know the erase unit, or --no-erase "
                "if the device needs no erase before writing.")

        start, page_size = first
        if start != offset:
            raise LoadError(
                f"the dictionary partition starts at 0x{offset:x}, inside the erase "
                f"page at 0x{start:x} ({page_size} bytes). Erasing it would destroy "
                f"whatever lives before the partition.\n"
                "Move the partition onto a page boundary, or pass --no-erase.")

        last = probe_page(session, device, offset + length - 1, 'flash page_info')
        if not last:
            raise LoadError("the target stopped reporting its page layout mid-probe")

        size = last[0] + last[1] - offset

    if partition_size is not None and size > partition_size:
        raise LoadError(
            f"erasing {size} bytes from 0x{offset:x} would run past the "
            f"{partition_size} byte dictionary partition and destroy the next one.\n"
            "The partition is smaller than the flash device's erase unit; grow it, "
            "or pass --no-erase.")

    if partition_size is None:
        logger.warning("partition size unknown, erasing %d bytes at 0x%x on trust",
                       size, offset)

    print(f"extdict_load: erasing {size} bytes at 0x{offset:x} on '{device}'",
          file=sys.stderr)

    # Erase is the one operation that can take seconds on a NOR part.
    timeout = session.timeout + ERASE_SECONDS_PER_64K * (1 + size // 65536)
    out = session.command(f'flash erase {device} 0x{offset:x} {size}', timeout=timeout)
    check_common_errors(out, device, 'flash erase')

    match = RE_ERASE_FAIL.search(out)
    if match:
        raise LoadError(f"'flash erase {device} 0x{offset:x} {size}' failed with "
                        f"code {match.group(1)}.\n"
                        "A negative EINVAL (-22) usually means the offset or the size "
                        "is not a multiple of the device's erase unit.")

    if not RE_ERASE_OK.search(out):
        if out.strip():
            raise LoadError(f"unexpected reply to 'flash erase':\n{session.tail()}")
        # cmd_erase() is compiled to a bare 'return -ENOTSUP' when the target
        # has no CONFIG_FLASH_HAS_EXPLICIT_ERASE, and the shell prints nothing
        # for a non-zero handler return.
        logger.warning("the target printed nothing for 'flash erase'; it most likely "
                       "has CONFIG_FLASH_HAS_EXPLICIT_ERASE=n and needs no erase")

    return size


class Progress:
    """Percentage counter on stderr, gentle on non-terminals."""

    def __init__(self, label, total):
        self.label = label
        self.total = max(total, 1)
        self.tty = sys.stderr.isatty()
        self.last = -1

    def update(self, done):
        percent = min(100, done * 100 // self.total)
        if percent == self.last or (not self.tty and percent // 10 == self.last // 10):
            return
        self.last = percent
        if self.tty:
            print(f"\rextdict_load: {self.label} {done}/{self.total} B ({percent}%)",
                  end='', file=sys.stderr, flush=True)
        else:
            print(f"extdict_load: {self.label} {done}/{self.total} B ({percent}%)",
                  file=sys.stderr, flush=True)

    def done(self):
        if self.tty and self.last >= 0:
            print(file=sys.stderr, flush=True)


def stream_image(session, data, chunk_size, delay, ack_paced=True):
    """Feed the raw image to a shell that is already in bypass mode.

    The target absorbs data far more slowly than the line rate: every
    FLASH_LOAD_BUF_MAX (256) bytes it performs a flash page program while the
    shell thread is not draining RX. Measured on an nRF5340 DK + MX25R64 the
    sustainable rate is around 2.5 kB/s against a 11.5 kB/s wire, so a host
    that simply streams overruns the RX ring and the load stalls.

    Note the ring is not the binding constraint once this pacing is in place:
    at most one buffer is in flight, and raising the target's ring from 4096 to
    16384 was measured to stall at the identical offset when the application
    was running. See doc/flashing.md, "The application must be quiescent".

    Rather than guess a delay, pace on the target's own acknowledgements:
    bypass_cb() prints "Written chunk N" after every buffer it commits, so
    waiting for that counter to advance clocks the transfer at exactly the
    speed the flash can take, on any board. `delay` remains available as a
    fallback for targets that do not print the acknowledgements.
    """
    progress = Progress('sending', len(data))
    sent = 0

    try:
        while sent < len(data):
            piece = data[sent:sent + chunk_size]
            try:
                session.ser.write(piece)
                # tcdrain(): do not let the host queue more than one chunk
                # ahead of the wire, so the target's RX ring never has to hold
                # more than one chunk while a flash write blocks the shell
                # thread.
                session.ser.flush()
            except serial.SerialTimeoutException:
                raise LoadError(f"the serial port stopped accepting data after "
                                f"{sent} of {len(data)} bytes") from None
            except (serial.SerialException, OSError) as err:
                raise LoadError(f"serial write failed after {sent} bytes: "
                                f"{err}") from None

            sent += len(piece)
            progress.update(sent)

            if delay:
                time.sleep(delay)

            # Consume the target's "Written chunk N" acknowledgements as they
            # come, both to keep the host buffer short and to notice a failing
            # write before the whole image has been pushed at it.
            session.pump(block=False)
            if RE_WRITE_ERROR.search(session.text):
                raise LoadError(f"the target failed a flash write after {sent} bytes:\n"
                                f"{session.tail()}")

            if ack_paced:
                # One acknowledgement is due per FLASH_LOAD_BUF bytes committed;
                # do not get further ahead than one buffer.
                due = (sent - FLASH_LOAD_BUF) // FLASH_LOAD_BUF
                if due > 0:
                    deadline = time.monotonic() + ACK_TIMEOUT
                    while len(RE_CHUNK.findall(session.text)) < due:
                        if time.monotonic() >= deadline:
                            raise LoadError(
                                f"the target stopped acknowledging after {sent} of "
                                f"{len(data)} bytes (saw "
                                f"{len(RE_CHUNK.findall(session.text))} of {due} "
                                f"'Written chunk' replies).\n"
                                "Measured cause: the transfer only completes while the "
                                "application is quiescent. An application that is "
                                "actively running (logging, driving peripherals) starves "
                                "the shell thread of the RX servicing a bypass transfer "
                                "needs, and the load stalls part-way - raising the RX "
                                "ring or shrinking the chunk does NOT fix it.\n"
                                "Two proven remedies:\n"
                                "  1. provision while the application is idle (reset and "
                                "wait for it to settle, or provision from a bring-up "
                                "build that does not run the application loop); or\n"
                                "  2. throttle hard: --chunk 128 --chunk-delay 0.05 "
                                "(~2.5 kB/s, verified to survive an active application).")
                        session.pump(block=False)
                        time.sleep(0.001)
                        if RE_WRITE_ERROR.search(session.text):
                            raise LoadError(
                                f"the target failed a flash write after {sent} "
                                f"bytes:\n{session.tail()}")
    finally:
        progress.done()

    return sent


def load_image(session, device, offset, data, chunk_size, delay):
    """Run 'flash load' and stream the image. Returns the target's report."""
    size = len(data)
    session.reset()
    session.send_line(f'flash load {device} 0x{offset:x} {size}')

    index, match = session.expect(
        [RE_LOAD_SEND, RE_LOAD_ALIGN, RE_LOAD_BUF_SMALL, RE_DEV_NOT_FOUND,
         RE_NO_DEV, RE_CMD_NOT_FOUND, RE_LOAD_BUSY],
        what="the 'Send N bytes to complete flash load command' acknowledgement")

    if index == 1:
        raise AlignmentError(int(match.group(1)))

    if index == 2:
        raise LoadError(
            f"the target's flash write-block size ({match.group(1)} bytes) is larger "
            "than the flash shell's 256 byte load buffer, so 'flash load' cannot be "
            "used on this device (see FLASH_LOAD_BUF_MAX in flash_shell.c).")

    if index == 6:
        raise LoadError("the target is already in a 'flash load' bypass. Reset the "
                        "board and try again.")

    if index > 2:
        check_common_errors(session.text, device, 'flash load')
        raise LoadError(f"'flash load' was refused:\n{session.tail()}")

    acked = int(match.group(1))
    if acked != size:
        raise LoadError(f"the target expects {acked} bytes but the image is {size}")

    # set_bypass() prints "Loading..." and then arms the bypass; by the time
    # that line has crossed the wire the callback is installed.
    try:
        session.expect([RE_LOADING], timeout=min(session.timeout, 2.0),
                       what="the 'Loading...' acknowledgement")
    except LoadError:
        logger.warning("no 'Loading...' from the target; streaming anyway")

    stream_image(session, data, chunk_size, delay)

    try:
        session.expect([RE_LOAD_DONE, RE_WRITE_ERROR],
                       what="the target's 'Read all' completion")
    except LoadError:
        raise LoadError(
            "the target never reported 'Read all' after the whole image was sent.\n"
            "Bytes were dropped mid-transfer. Measured cause: a bypass transfer only "
            "completes reliably while the application is quiescent. The target is "
            "still in bypass mode - reset the board, then either provision while the "
            "application is idle or retry with --chunk 128 --chunk-delay 0.05.") from None

    if RE_WRITE_ERROR.search(session.text):
        raise LoadError(f"the target reported a failed flash write:\n{session.tail()}")

    out = session.wait_prompt()
    chunks = RE_CHUNK.findall(out)

    # Everything the target said that was not the command echo, the two
    # handshake lines or one of the per-buffer acknowledgements - normally
    # just "Read all", but any complaint lands here too.
    noise = (RE_CHUNK, RE_LOAD_SEND, RE_LOADING)
    report = [line.strip() for line in out.split('\n')
              if line.strip() and not line.strip().startswith('flash load ')
              and not any(pattern.match(line.strip()) for pattern in noise)]

    return chunks, report


class AlignmentError(Exception):
    """cmd_load() rejected the size; carries the write-block size it wants."""

    def __init__(self, align):
        super().__init__(f"size must be {align} bytes aligned")
        self.align = align


def parse_hexdump(text, offset, count):
    """Decode the lines shell_hexdump_line() prints for 'flash read'.

    The layout is '%08X: ' then 16 '%02x ' groups with an extra space after
    the eighth, then '|', the printable column, and a closing '|'. Splitting
    at the first '|' keeps a printable '|' in the data from confusing this.
    """
    data = bytearray()
    expect = offset

    for match in RE_HEXDUMP.finditer(text):
        addr = int(match.group(1), 16)
        if addr != expect:
            raise LoadError(f"'flash read' returned offset 0x{addr:08x} where "
                            f"0x{expect:08x} was expected")

        hexpart = match.group(2).split('|', 1)[0]
        try:
            row = bytes(int(token, 16) for token in hexpart.split())
        except ValueError:
            raise LoadError(f"cannot parse the hexdump line '{match.group(0)}'") from None

        data += row
        expect += len(row)

    if len(data) != count:
        raise LoadError(f"'flash read' returned {len(data)} bytes, expected {count}")

    return bytes(data)


def read_back(session, device, offset, count):
    """'flash read' a range and return the bytes."""
    out = session.command(f'flash read {device} 0x{offset:x} {count}')
    check_common_errors(out, device, 'flash read')

    if RE_READ_ERROR.search(out):
        raise LoadError(f"the target could not read back 0x{offset:x}:\n{session.tail()}")

    return parse_hexdump(out, offset, count)


def first_difference(a, b):
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def verify(session, device, offset, data, full):
    """Read the image back and check it against what was sent."""
    count = len(data) if full else HEADER_LEN

    if full:
        progress = Progress('verifying', count)
        got = bytearray()
        try:
            while len(got) < count:
                block = min(VERIFY_READ_BLOCK, count - len(got))
                got += read_back(session, device, offset + len(got), block)
                progress.update(len(got))
        finally:
            progress.done()
        got = bytes(got)
    else:
        got = read_back(session, device, offset, count)

    if got[:4] != MAGIC:
        raise LoadError(
            f"verification failed: the partition starts with {bytes(got[:4])!r}, not the "
            f"{MAGIC.decode()} magic ({' '.join(f'0x{b:02X}' for b in MAGIC)}).\n"
            "Nothing usable was written - check the device name and offset.")

    if got != data[:count]:
        at = first_difference(got, data)
        raise LoadError(
            f"verification failed: the first {count} bytes read back differ from the "
            f"image at offset {at} (target 0x{got[at]:02x}, image 0x{data[at]:02x}).\n"
            "Bytes were dropped or the partition was not erased. Retry with a smaller "
            "--chunk or a larger --chunk-delay.")

    return count


# -------------------------------------------------------------------- main

RE_LOG_NO_CMD = re.compile(r'log: command not found|Logger backends? not found|unknown parameter')


def quiet_logs(session, backend):
    """Stop the log backend writing to the console for the transfer.

    The extdict backend writes with uart_poll_out() while the shell drives the
    same UART interrupt-driven. During a 'flash load' bypass transfer the two
    corrupt each other and bytes go missing, so an application that logs while
    provisioning runs will fail the load. Halting the backend removes the
    conflict entirely.

    Returns the backend name to resume afterwards, or None when the target
    cannot be quieted (no CONFIG_LOG_CMDS, or a different backend name).
    """
    out = session.command('log list_backends')
    if RE_LOG_NO_CMD.search(out) or 'command not found' in out:
        logger.info("target has no 'log' shell commands (CONFIG_LOG_CMDS=n); "
                    "the console cannot be quieted from here")
        return None

    names = [ln.strip() for ln in clean_text(out).splitlines()
             if ln.strip() and not ln.strip().startswith('log ')
             and 'uart:~$' not in ln]
    if backend and backend not in names:
        logger.info("backend %r not listed by the target (saw %s)", backend, names or '<none>')
    target = backend if (backend and backend in names) else (names[0] if names else None)
    if target is None:
        return None

    out = session.command(f'log backend {target} halt')
    if RE_LOG_NO_CMD.search(out):
        return None

    logger.info("halted log backend %r for the transfer", target)
    return target


def resume_logs(session, backend):
    """Undo quiet_logs(); best effort, never fatal."""
    if not backend:
        return
    try:
        session.command(f'log backend {backend} go')
        logger.info("resumed log backend %r", backend)
    except LoadError:
        logger.warning("could not resume log backend %r; reset the board", backend)


def console_is_idle(session, window=1.0):
    """True when the target emits nothing for `window` seconds.

    A 'flash load' bypass transfer only completes reliably against a quiescent
    application; this is the cheap pre-flight that says whether that holds.
    """
    session.pump(block=False)
    before = len(session.text)
    deadline = time.monotonic() + window
    while time.monotonic() < deadline:
        session.pump(block=False)
        time.sleep(0.05)
    return len(session.text) == before


def provision(args, image, names, offset, partition_size, chunk):
    """Run the whole exchange; returns (device used, verified byte count)."""
    session = ShellSession(args.port, args.baud, args.prompt, args.timeout)

    try:
        session.sync()
        logger.info("shell prompt found on %s", args.port)

        # Fails loudly and early when no candidate name resolves, before
        # anything has been erased.
        device, first_page = pick_device(session, names, offset)

        # Console traffic before the log backend is halted is the only signal the
        # host has that the application is running. It matters: a bypass transfer
        # only completes reliably against a quiescent application.
        app_busy = not console_is_idle(session)
        if app_busy:
            logger.warning(
                "the target is emitting log output, so the application is running. A "
                "'flash load' transfer is unreliable in that state; if this stalls, "
                "provision while the application is idle or retry with "
                "--chunk 128 --chunk-delay 0.05.")

        halted = None
        if not args.no_quiet:
            halted = quiet_logs(session, args.log_backend)
            if halted is None:
                logger.warning(
                    "could not silence the target's logging. If the load fails, "
                    "provision from a quiet console (reset and wait for the "
                    "application to go idle) or build with CONFIG_LOG_CMDS=y.")

        erased = None
        if not args.no_erase:
            erased = erase_range(session, device, offset, len(image.data),
                                 partition_size, args.erase_size, first_page)

        # A target names its write-block size once; a second disagreement means
        # it is not answering coherently, so bound the retry rather than spin.
        for attempt in range(MAX_ALIGN_RETRIES + 1):
            try:
                chunks, report = load_image(session, device, offset, image.data,
                                            chunk, args.chunk_delay)
                break
            except AlignmentError as err:
                if attempt == MAX_ALIGN_RETRIES:
                    raise LoadError(
                        f"the target reported a new write-block size "
                        f"({err.align} bytes) {MAX_ALIGN_RETRIES + 1} times running; "
                        "it is not answering coherently. Pass --align explicitly."
                    ) from None
                # cmd_load() names the device's write-block size in its error
                # message, which is the one place the host can learn it.
                logger.warning("the target's write-block size is %d bytes, not %d; "
                               "re-padding", err.align, args.align)
                args.align = err.align
                image.pad(err.align)
                if partition_size is not None and len(image.data) > partition_size:
                    raise LoadError(
                        f"padded to {len(image.data)} bytes the image no longer fits "
                        f"the {partition_size} byte dictionary partition") from None
                if erased is not None and len(image.data) > erased:
                    erased = erase_range(session, device, offset, len(image.data),
                                         partition_size, args.erase_size, first_page)

        print(f"extdict_load: target wrote {len(chunks)} chunks: "
              f"{'; '.join(report) if report else '(no further output)'}",
              file=sys.stderr)

        verified = 0
        if not args.no_verify:
            verified = verify(session, device, offset, image.data, args.verify_full)

        resume_logs(session, halted)

        return device, verified
    finally:
        # Leave the console talking again even when the transfer failed, so the
        # operator can see what the target says next.
        try:
            resume_logs(session, locals().get('halted'))
        except Exception:  # noqa: BLE001 - never mask the original failure
            pass
        session.close()


def main(argv=None):
    args = parse_args(argv)

    logging.basicConfig(format='extdict_load: %(levelname)s: %(message)s',
                        level=logging.INFO if args.verbose else logging.WARNING)

    image = read_image(args.image)

    if image.region_count == 0 or image.payload_len == 0:
        if not args.allow_empty:
            raise LoadError(
                f"'{args.image}' carries no regions: there is nothing to provision.\n"
                "The build's log_strings section was empty or missing, which normally "
                "means the strings were never stripped. Check that the build has "
                "CONFIG_LOG_FMT_SECTION_STRIP=y and that no backend selected "
                "LOG_OUTPUT (CONFIG_SHELL_LOG_BACKEND=n, CONFIG_LOG_BACKEND_UART=n). "
                "Pass --allow-empty to write it anyway.")
        logger.warning("the image carries no regions (--allow-empty)")

    names, offset, partition_size, chunk = resolve_target(args, image)

    image.pad(args.align)
    if image.pad_len:
        logger.info("padded %d bytes of 0xff to reach a %d byte multiple",
                    image.pad_len, args.align)

    if partition_size is not None and len(image.data) > partition_size:
        raise LoadError(f"the image is {len(image.data)} bytes but the dictionary "
                        f"partition holds {partition_size}; grow log_dict_partition")

    print(f"extdict_load: {args.image}: {len(image.data)} B"
          f"{f' ({image.pad_len} B 0xff pad)' if image.pad_len else ''}, "
          f"{image.region_count} region(s), build_id 0x{image.build_id:016x} "
          f"'{image.build_str}'", file=sys.stderr)
    print(f"extdict_load: target '{names[0]}' offset 0x{offset:x} on {args.port} "
          f"@ {args.baud}, {chunk} B chunks", file=sys.stderr)

    device, verified = provision(args, image, names, offset, partition_size, chunk)

    print(f"extdict_load: wrote {len(image.data)} bytes to '{device}' at 0x{offset:x}"
          f"{f', verified {verified} B' if verified else ''}. "
          f"Reset the target to pick up the new dictionary.", file=sys.stderr)

    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except LoadError as exc:
        print(f"extdict_load: error: {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nextdict_load: interrupted; if a 'flash load' was in progress the "
              "target is still in bypass mode - reset the board", file=sys.stderr)
        sys.exit(130)
