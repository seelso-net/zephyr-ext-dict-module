# Copyright (c) 2026 Adrian Soltys <adriansoltys@seelso.net>
#
# SPDX-License-Identifier: MIT OR Apache-2.0

"""A fake Zephyr flash-shell target, on a pty, for the extdict_load.py tests.

The point of the protocol half of the suite is that nothing about
extdict_load.py's dialect is asserted against a mock of itself: the target
side is written from zephyr/drivers/flash/flash_shell.c, and every string it
prints is quoted from there (or from subsys/shell/shell_utils.c for the
hexdump and subsys/logging/log_cmds.c for the 'log' commands).

A pty is used rather than a socket because it is what a serial port is:
pyserial opens the slave path with the same code path it uses for
/dev/ttyACM1, termios and all, so ShellSession is exercised unmodified.

Faithfulness notes, all of them deliberate:

* 'flash load' does not print a prompt when it arms the bypass - shell.c's
  state_set() only prints one when ctx->bypass is NULL (shell.c:123) - and
  prints one after bypass_cb() has released it.
* bypass_cb() commits in FLASH_LOAD_BUF_MAX (256) byte units, aligned down to
  the device's write-block size, and prints "Written chunk N" per commit,
  including the short final one. That counter is what paces the loader.
* Errors and warnings are wrapped in the VT100 colours CONFIG_SHELL_VT100_COLORS
  puts around shell_error()/shell_warn(), so the host's escape stripping is
  under test too.
* The one place this does NOT copy flash_shell.c is bypass_cb()'s inner
  MIN(to_copy, buf_size - boff): upstream ignores `copied` there, which
  over-reads the receive buffer whenever a single callback delivers more than
  one buffer. The fake implements the evident intent instead - the fake target
  must not be the thing that decides whether the loader is correct.

Everything the target did is recorded (commands, erases, loads, reads, log
backend actions, and the exact bytes the bypass received) so a test can assert
on the protocol rather than on the loader's own report of it.

A FakeTarget always has a hard deadline. When it expires the pty master is
closed, which turns any read or write the loader is blocked in into an error:
a loader bug can fail this suite but it cannot hang it. pytest-timeout is not
installed in this container, so this is the only backstop there is.
"""

import errno
import os
import pty
import select
import termios
import threading
import time
import tty

#: FLASH_LOAD_BUF_MAX in drivers/flash/flash_shell.c.
FLASH_LOAD_BUF_MAX = 256

#: SHELL_HEXDUMP_BYTES_IN_LINE in include/zephyr/shell/shell.h.
HEXDUMP_BYTES_IN_LINE = 16

#: SHELL_VT100_COLOR_RED / _YELLOW and the reset, as z_shell_vfprintf() emits
#: them around shell_error() and shell_warn().
VT100_RED = '\x1b[1;31m'
VT100_YELLOW = '\x1b[1;33m'
VT100_RESET = '\x1b[0m'


class TargetError(Exception):
    """The fake target itself misbehaved (a bug in the test, not the loader)."""


class FlashDevice:
    """One flash device as the target's shell sees it."""

    def __init__(self, size=0x100000, page_size=4096, write_block_size=4,
                 page_layout=True, explicit_erase=True, erase_code=0,
                 fail_write_chunks=(), fail_read=False, write_latency=0.0,
                 corrupt_offsets=()):
        #: 0xff is the erased state of NOR flash.
        self.mem = bytearray(b'\xff' * size)
        self.size = size
        self.page_size = page_size
        self.write_block_size = write_block_size
        #: False models a driver without CONFIG_FLASH_PAGE_LAYOUT support:
        #: flash_get_page_info_by_offs() fails and cmd_page_info() says so.
        self.page_layout = page_layout
        #: False models CONFIG_FLASH_HAS_EXPLICIT_ERASE=n, where cmd_erase()
        #: is compiled down to 'return -ENOTSUP' and prints nothing at all.
        self.explicit_erase = explicit_erase
        #: Non-zero makes flash_erase() fail with that code.
        self.erase_code = erase_code
        #: Chunk indices whose flash_write() returns an error.
        self.fail_write_chunks = set(fail_write_chunks)
        self.fail_read = fail_read
        #: Seconds spent inside flash_write(), i.e. not draining RX. This is
        #: what makes the acknowledgement pacing observable.
        self.write_latency = write_latency
        #: Offsets whose byte is flipped after being written, modelling a
        #: corrupt or unerased cell that only read-back can catch.
        self.corrupt_offsets = set(corrupt_offsets)

    def erase(self, offset, size):
        if self.erase_code:
            return self.erase_code
        if offset % self.page_size or size % self.page_size:
            return -22  # -EINVAL, as nrf_qspi_nor.c returns.
        if offset + size > self.size:
            return -22
        self.mem[offset:offset + size] = b'\xff' * size
        return 0

    def write(self, offset, data, chunk):
        if self.write_latency:
            time.sleep(self.write_latency)
        if chunk in self.fail_write_chunks:
            return -5  # -EIO
        if offset + len(data) > self.size:
            return -22
        self.mem[offset:offset + len(data)] = data
        for bad in self.corrupt_offsets:
            if offset <= bad < offset + len(data):
                self.mem[bad] ^= 0xff
        return 0

    def read(self, offset, count):
        return bytes(self.mem[offset:offset + count])


class _Load:
    """cmd_load()'s module-level bypass state."""

    def __init__(self, device, name, addr, total, buf_size):
        self.device = device
        self.name = name
        self.addr = addr
        self.total = total
        self.buf_size = buf_size
        self.buf = bytearray()
        self.written = 0
        self.chunk = 0
        self.received = 0


def hexdump_line(offset, data):
    """shell_hexdump_line() from subsys/shell/shell_utils.c, byte for byte."""
    out = ['%08X: ' % offset]

    for i in range(HEXDUMP_BYTES_IN_LINE):
        if i > 0 and i % 8 == 0:
            out.append(' ')
        out.append('%02x ' % data[i] if i < len(data) else '   ')

    out.append('|')

    for i in range(HEXDUMP_BYTES_IN_LINE):
        if i > 0 and i % 8 == 0:
            out.append(' ')
        if i < len(data):
            char = data[i]
            out.append(chr(char) if 32 <= char <= 126 else '.')
        else:
            out.append(' ')

    out.append('|')
    return ''.join(out)


class FakeTarget:
    """A Zephyr shell with the 'flash' and 'log' commands, on a pty.

    Start it, point extdict_load.py at :attr:`port`, and read the recorded
    protocol back off the instance afterwards.
    """

    def __init__(self, devices=None, prompt='uart:~$ ',
                 backends=('log_backend_extdict', 'log_backend_uart'),
                 flash_shell=True, log_cmds=True, colors=True,
                 drop_after=None, load_reply=None, load_reply_limit=None,
                 page_info_reply=None, erase_reply=None, load_size_delta=0,
                 announce_loading=True, noise_interval=None, deadline=30.0):
        if devices is None:
            devices = {'mx25r6435f@0': FlashDevice()}
        self.devices = dict(devices)
        #: Extra names the shell resolves to the same device, as
        #: shell_device_get_binding() does for DT node labels.
        self.aliases = {}
        self.prompt = prompt
        self.backends = list(backends)
        self.flash_shell = flash_shell
        self.log_cmds = log_cmds
        self.colors = colors
        #: Consume but silently discard everything past this many bypass
        #: bytes, and stop acknowledging - the measured on-target failure
        #: (uart_rx_handle() drops what does not fit the RX ring, and bypass
        #: mode has neither acknowledgement of receipt nor retransmit).
        self.drop_after = drop_after
        #: Raw refusal to answer 'flash load' with instead of the handshake.
        self.load_reply = load_reply
        #: Stop refusing (and hang up) after this many attempts, so a loader
        #: that retries forever ends the test instead of running it forever.
        self.load_reply_limit = load_reply_limit
        #: Raw replies to answer 'flash page_info' / 'flash erase' with, for
        #: the branches that exist because a target can always say something
        #: the host has no rule for.
        self.page_info_reply = page_info_reply
        self.erase_reply = erase_reply
        #: Announce a byte count other than the one that was asked for.
        self.load_size_delta = load_size_delta
        #: False omits set_bypass()'s "Loading..." line, which the loader
        #: treats as a warning rather than a failure.
        self.announce_loading = announce_loading
        #: Emit an unsolicited log line this often, i.e. a running application.
        self.noise_interval = noise_interval
        self.deadline = deadline

        self.commands = []
        self.erases = []
        self.loads = []
        self.reads = []
        self.page_infos = []
        self.log_actions = []
        self.backend_active = {name: True for name in self.backends}
        #: Every byte the bypass was fed, dropped ones included.
        self.received = bytearray()
        #: (chunk index, bypass bytes received so far) at the moment each
        #: flash_write() starts - i.e. how far ahead of the acknowledgements
        #: the host had got at the one moment the shell stops draining RX.
        self.commit_marks = []
        self.timed_out = False
        self.failure = None

        self._load = None
        self._master = None
        self._slave = None
        self._thread = None
        self._stop = threading.Event()
        self._deadline_at = None
        self._next_noise = None
        self._load_attempts = 0
        self.port = None

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        self._master, self._slave = pty.openpty()
        self.port = os.ttyname(self._slave)
        # Raw both ways before a single byte moves: the default line
        # discipline would echo the master's writes straight back at it and
        # translate newlines on the way out.
        tty.setraw(self._slave, termios.TCSANOW)
        self._deadline_at = time.monotonic() + self.deadline
        self._next_noise = time.monotonic() + (self.noise_interval or 0.0)
        self._thread = threading.Thread(target=self._run, name='fake-target',
                                        daemon=True)
        self._thread.start()
        return self.port

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5.0)
            if self._thread.is_alive():  # pragma: no cover - would be a bug here
                raise TargetError("the fake target thread did not stop")
        self._close()
        if self.failure is not None:
            raise TargetError(f"fake target failed: {self.failure}")

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    def _close(self):
        for attr in ('_master', '_slave'):
            fd = getattr(self, attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, attr, None)

    # -- plumbing ----------------------------------------------------------

    def _expired(self):
        return time.monotonic() >= self._deadline_at

    def _run(self):
        pending = b''
        try:
            while not self._stop.is_set():
                if self._expired():
                    # Hang up. Whatever the loader is blocked in fails now.
                    self.timed_out = True
                    break

                if self.noise_interval and self._load is None:
                    now = time.monotonic()
                    if now >= self._next_noise:
                        self._next_noise = now + self.noise_interval
                        self._print('[00:00:00.000,000] <inf> app: still running')

                try:
                    ready, _, _ = select.select([self._master], [], [], 0.02)
                except (OSError, ValueError):
                    break
                if not ready:
                    continue

                try:
                    data = os.read(self._master, 4096)
                except OSError as err:
                    if err.errno in (errno.EIO, errno.EBADF):
                        break  # the loader closed the port
                    raise
                if not data:
                    break

                pending = self._consume(pending + data)
        except Exception as err:  # noqa: BLE001 - surfaced by stop()
            self.failure = f"{type(err).__name__}: {err}"
        finally:
            self._close()

    def _write(self, text):
        data = text.encode('latin-1') if isinstance(text, str) else text
        while data:
            if self._expired() or self._master is None:
                self.timed_out = True
                return
            try:
                _, ready, _ = select.select([], [self._master], [], 0.02)
                if not ready:
                    continue
                data = data[os.write(self._master, data):]
            except OSError as err:
                if err.errno in (errno.EIO, errno.EBADF):
                    return
                raise

    def _print(self, text=''):
        """shell_print(): one line, CRLF terminated."""
        self._write(text.replace('\n', '\r\n') + '\r\n')

    def _error(self, text):
        """shell_error(): red when CONFIG_SHELL_VT100_COLORS is on."""
        if self.colors:
            self._write(VT100_RED + text.replace('\n', '\r\n') +
                        VT100_RESET + '\r\n')
        else:
            self._print(text)

    def _warn(self, text):
        if self.colors:
            self._write(VT100_YELLOW + text.replace('\n', '\r\n') +
                        VT100_RESET + '\r\n')
        else:
            self._print(text)

    def _prompt(self):
        self._write(self.prompt)

    # -- input -------------------------------------------------------------

    def _consume(self, data):
        while data:
            if self._load is not None:
                data = data[self._bypass(data):]
                continue

            cut = min((i for i in (data.find(b'\n'), data.find(b'\r'))
                       if i >= 0), default=-1)
            if cut < 0:
                self._write(data)  # echo, as a shell with echo on does
                return b''

            line, data = data[:cut], data[cut + 1:]
            self._write(line + b'\r\n')
            self._execute(line.decode('latin-1').strip())
        return b''

    # -- commands ----------------------------------------------------------

    def _device(self, name):
        if name in self.devices:
            return self.devices[name]
        if name in self.aliases:
            return self.devices[self.aliases[name]]
        return None

    def _execute(self, line):
        self.commands.append(line)
        argv = line.split()

        if not argv:
            self._prompt()
            return

        handler = {'flash': self._cmd_flash, 'log': self._cmd_log}.get(argv[0])
        if handler is None:
            # shell.c:1186, SHELL_MSG_CMD_NOT_FOUND, first level only.
            self._error(f"{argv[0]}: command not found")
            self._prompt()
            return

        handler(argv)

    def _cmd_flash(self, argv):
        if not self.flash_shell:
            self._error("flash: command not found")
            self._prompt()
            return

        sub = argv[1] if len(argv) > 1 else ''
        handler = {'page_info': self._flash_page_info,
                   'erase': self._flash_erase,
                   'load': self._flash_load,
                   'read': self._flash_read}.get(sub)
        if handler is None:
            self._error(f"flash: unknown parameter: {sub}")
            self._prompt()
            return

        handler(argv)

    def _resolve(self, argv, index=2):
        """parse_helper(): the device, or None after complaining like it does."""
        if len(argv) <= index:
            self._error("No flash device specified (required)")
            return None
        device = self._device(argv[index])
        if device is None:
            self._error("Given flash device was not found")
            return None
        return device

    def _flash_page_info(self, argv):
        device = self._resolve(argv)
        if device is None:
            self._prompt()
            return

        addr = int(argv[3], 16)  # parse_helper() uses base 16
        self.page_infos.append((argv[2], addr))

        if self.page_info_reply is not None:
            self._print(self.page_info_reply)
            self._prompt()
            return

        if not device.page_layout:
            self._error("Could not determine page size, error code -88.")
            self._prompt()
            return

        start = addr - (addr % device.page_size)
        self._print(f"Page for address 0x{addr:x}:\n"
                    f"start offset: 0x{start:x}\n"
                    f"size: {device.page_size}\n"
                    f"index: {start // device.page_size}")
        self._prompt()

    def _flash_erase(self, argv):
        device = self._resolve(argv)
        if device is None:
            self._prompt()
            return

        if not device.explicit_erase:
            # cmd_erase() is 'return -ENOTSUP' with no output at all.
            self._prompt()
            return

        offset = int(argv[3], 16)
        size = int(argv[4], 0)
        self.erases.append((argv[2], offset, size))

        if size == 0:
            self._error("Invalid size: 0")
            self._prompt()
            return

        if self.erase_reply is not None:
            self._print(self.erase_reply)
            self._prompt()
            return

        code = device.erase(offset, size)
        if code:
            self._error(f"Erase Failed, code {code}.")
        else:
            self._print("Erase success.")
        self._prompt()

    def _flash_load(self, argv):
        device = self._resolve(argv)
        if device is None:
            self._prompt()
            return

        offset = int(argv[3], 16)
        size = int(argv[4], 0)
        self.loads.append((argv[2], offset, size))
        self._load_attempts += 1

        if self.load_reply is not None:
            if (self.load_reply_limit is not None and
                    self._load_attempts > self.load_reply_limit):
                # Give up on a host that will not stop asking, rather than
                # let it retry until the test times out.
                self.timed_out = True
                self._stop.set()
                return
            self._error(self.load_reply)
            self._prompt()
            return

        block = device.write_block_size
        if size % block:
            self._error(f"Size must be {block} bytes aligned")
            self._prompt()
            return

        if FLASH_LOAD_BUF_MAX < block:
            self._error("Size of buffer is too small to be aligned to "
                        f"{block}.")
            self._prompt()
            return

        buf_size = FLASH_LOAD_BUF_MAX - (FLASH_LOAD_BUF_MAX % block)
        if buf_size != FLASH_LOAD_BUF_MAX:
            self._warn(f"Load buffer was not aligned to {block}.")
            self._warn("Effective load buffer size was set from "
                       f"{FLASH_LOAD_BUF_MAX} to {buf_size}")

        self._print("Send %d bytes to complete flash load command"
                    % (size + self.load_size_delta))
        # set_bypass() prints this, and no prompt follows while the bypass
        # is armed (shell.c:123).
        if self.announce_loading:
            self._print("Loading...")
        self._load = _Load(device, argv[2], offset, size, buf_size)

    def _flash_read(self, argv):
        device = self._resolve(argv)
        if device is None:
            self._prompt()
            return

        addr = int(argv[3], 16)
        count = int(argv[4], 0) if len(argv) > 4 else 1
        self.reads.append((argv[2], addr, count))

        if device.fail_read:
            self._error("Read ERROR!")
            self._prompt()
            return

        upto = 0
        while upto < count:
            todo = min(count - upto, HEXDUMP_BYTES_IN_LINE)
            self._print(hexdump_line(addr, device.read(addr, todo)))
            addr += todo
            upto += todo

        self._print('')  # cmd_read()'s trailing shell_print(sh, "")
        self._prompt()

    def _cmd_log(self, argv):
        if not self.log_cmds:
            self._error("log: command not found")
            self._prompt()
            return

        if len(argv) > 1 and argv[1] == 'list_backends':
            for index, name in enumerate(self.backends):
                status = 'enabled' if self.backend_active[name] else 'disabled'
                self._write(f"{name}\r\n\t- Status: {status}\r\n"
                            f"\t- ID: {index}\r\n\r\n")
            self._prompt()
            return

        if len(argv) > 3 and argv[1] == 'backend' and argv[3] in ('halt', 'go'):
            name = argv[2]
            if name not in self.backend_active:
                self._error(f"Invalid backend: {name}")
                self._prompt()
                return
            self.log_actions.append((argv[3], name))
            self.backend_active[name] = argv[3] == 'go'
            self._prompt()
            return

        self._error(f"log: unknown parameter: {argv[1] if len(argv) > 1 else ''}")
        self._prompt()

    # -- bypass ------------------------------------------------------------

    def _bypass(self, data):
        """bypass_cb() from flash_shell.c. Returns bytes consumed."""
        state = self._load
        self.received += data
        seen_before = state.received
        state.received += len(data)
        consumed = len(data)

        if self.drop_after is not None:
            # Past the drop point the bytes still leave the host and still
            # leave the wire - they are read into a dummy and thrown away
            # (shell_uart.c:146), so nothing is written and nothing is
            # acknowledged from here on.
            keep = max(0, min(len(data), self.drop_after - seen_before))
            data = data[:keep]
            if not data:
                return consumed

        left = state.total - state.written - len(state.buf)
        to_copy = min(len(data), left)
        copied = 0

        while copied < to_copy:
            room = state.buf_size - len(state.buf)
            take = min(to_copy - copied, room)
            state.buf += data[copied:copied + take]
            copied += take

            if len(state.buf) == state.buf_size:
                self._commit(state, state.buf_size, final=False)

        if (state.written < state.total and
                state.written + len(state.buf) >= state.total):
            if not self._commit(state, len(state.buf), final=True):
                return consumed

        if state.written >= state.total:
            self._load = None
            self._print("Read all")
            self._prompt()

        return consumed

    def _commit(self, state, length, final):
        """One flash_write() of the load buffer, and its acknowledgement."""
        self.commit_marks.append((state.chunk, state.received))
        addr = state.addr + state.written
        code = state.device.write(addr, bytes(state.buf[:length]), state.chunk)

        if code and final:
            # The partial-write path releases the bypass and gives up.
            self._load = None
            self._error(f"Write to addr {addr:x} on dev 0x2000f000 ERROR!")
            self._prompt()
            return False

        if code:
            # The full-buffer path only complains; it keeps going.
            self._error(f"Write to addr {addr:x} on dev 0x2000f000 ERROR!")

        self._print(f"Written chunk {state.chunk}")
        state.written += length
        state.chunk += 1
        state.buf = state.buf[length:]
        return True
