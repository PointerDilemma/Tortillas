"""
This module provides functionality, to create and communicate with a
qemu process.
"""

from __future__ import annotations

import os
import re
import select
import shlex
import subprocess
import threading
import time
from collections import deque
from enum import Enum
from logging import Logger
from pathlib import Path
from types import TracebackType
from typing import NamedTuple, TextIO, Type

from .constants import QEMU_SHUTDOWN_TIMEOUT_SECS
from .utils import get_logger


def _wait_for_qemu_exit(process: subprocess.Popen[bytes], logger: Logger) -> None:
    """Wait for qemu to exit, killing it if it does not quit in time."""
    try:
        process.wait(timeout=QEMU_SHUTDOWN_TIMEOUT_SECS)
    except subprocess.TimeoutExpired:
        logger.warning("Qemu did not quit in time, killing it")
        process.kill()
        process.wait()


class QemuInterface:
    """
    Withable class, that creates a qemu process and named pipes to communicate
    with that process.
    """

    def __init__(
        self,
        tmp_dir: Path,
        qcow2_path: Path,
        *,
        arch: str = "x86_64",
        logger: Logger | None = None,
        vmstate: str | None = None,
        interrupts: bool = True,
    ):
        self.logger = logger if logger else get_logger(f"QemuInterface {tmp_dir}")

        self.qcow2_path = qcow2_path
        self.tmp_dir: Path = tmp_dir

        self.arch = arch
        self.vmstate = vmstate
        self.interrupts = interrupts

        self.interrupt_watchdog: X86InterruptWatchdog
        self.process: subprocess.Popen[bytes]
        self.input: TextIO

        self._interrupt_log_read_fd: int | None = None
        self._interrupt_log_write_fd: int | None = None

    @property
    def fifos(self) -> Path:
        """Fifo path exluding `.in` and `.out`."""
        return self.tmp_dir / "qemu"

    @property
    def log_file(self) -> Path:
        """Log file path."""
        return self.tmp_dir / "out.log"

    def __enter__(self) -> QemuInterface:
        self.logger.debug("Creating pipes for qemu IO")

        os.mkfifo(self.fifos.with_suffix(".in"))
        os.mkfifo(self.fifos.with_suffix(".out"))

        if self.interrupts:
            self._interrupt_log_read_fd, self._interrupt_log_write_fd = os.pipe()

        self.logger.debug(f"Starting qemu (arch={self.arch})")

        self.process = self._popen_qemu()
        self.input = self.fifos.with_suffix(".in").open("w")  # noqa: SIM115

        if self.interrupts:
            assert self._interrupt_log_read_fd is not None
            assert self._interrupt_log_write_fd is not None

            os.close(self._interrupt_log_write_fd)
            self._interrupt_log_write_fd = None

            self.interrupt_watchdog = X86InterruptWatchdog(
                self, self._interrupt_log_read_fd
            )
            self.interrupt_watchdog.start()

        return self

    def __exit__(
        self,
        exc_type: Type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self.interrupts:
            self.interrupt_watchdog.stop()

        if self.is_alive():
            self.logger.debug("Quitting")
            self.monitor_command("quit\n")

        self.input.close()

        _wait_for_qemu_exit(self.process, self.logger)
        if self.process.stdout:
            self.process.stdout.close()

        os.remove(f"{self.fifos}.in")
        os.remove(f"{self.fifos}.out")

        if exc_type and exc_value:
            self.logger.error(
                "Error while running tests", exc_info=(exc_type, exc_value, traceback)
            )

    def _popen_qemu(self) -> subprocess.Popen[bytes]:
        pass_fds: tuple[int, ...] = ()
        log_destination = ""

        if self.interrupts:
            assert self._interrupt_log_write_fd is not None
            pass_fds = (self._interrupt_log_write_fd,)
            log_destination = f"-D /dev/fd/{self._interrupt_log_write_fd} "

        if self.arch in ("x86_64", "x86/64"):
            cmd = (
                f"qemu-system-x86_64 -m 8M -cpu qemu64 -accel tcg -no-reboot "
                f"-drive file={self.qcow2_path},index=0,media=disk,format=qcow2 "
                f"-debugcon file:{self.log_file} "
                f"-monitor pipe:{self.fifos} "
                f"{log_destination}"
                "-nographic -display none -serial /dev/null"
            )

        elif self.arch in ("x86_32", "x86/32"):
            cmd = (
                f"qemu-system-i386 -m 8M -cpu qemu32 -accel tcg -no-reboot "
                f"-drive file={self.qcow2_path},index=0,media=disk,format=qcow2 "
                f"-debugcon file:{self.log_file} "
                f"-monitor pipe:{self.fifos} "
                f"{log_destination}"
                "-nographic -display none -serial /dev/null"
            )

        else:
            raise NotImplementedError(
                f"Architecture {self.arch} not yet supported (yet)"
            )

        if self.vmstate:
            cmd += f" -loadvm {self.vmstate}"

        return subprocess.Popen(
            shlex.split(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            pass_fds=pass_fds,
        )

    def is_alive(self) -> bool:
        """Return, whether the qemu process is running."""
        if not self.input or self.process.poll() is not None:
            self.logger.error("Qemu_process not alive any more!")
            return False
        return True

    def monitor_command(self, command: str) -> None:
        """
        Send a qemu monitor command.
        See https://www.qemu.org/docs/master/system/monitor.html
        """
        if not self.is_alive():
            return

        try:
            written_n = self.input.write(command)
            self.input.flush()
        except BrokenPipeError:
            self.logger.error("Qemu process stopped while sending a monitor command")
            return
        # I ran into some problems without this sleep...
        # Sometimes got "tesT-pthread.." instead of "test_pthread"
        time.sleep(0.2)
        if len(command) != written_n:
            self.logger.error(
                f"Tried to send {len(command)} bytes to input pipe. "
                f"Actually send: {written_n}"
            )

    def sweb_input(self, string: str) -> None:
        """Input to sweb via qemu sendkey."""
        keymap = {
            "\n": "kp_enter",
            " ": "spc",
            ".": "dot",
            "_": "shift-minus",
            "-": "minus",
            "/": "slash",
        }
        for char in string:
            command = ""
            if char in keymap:
                command = f"sendkey {keymap[char]} 100\n"
            elif char.isupper():
                command = f"sendkey shift-{char.lower()} 100\n"
            else:
                command = f"sendkey {char} 100\n"

            self.monitor_command(command)


class _InterruptRecord(NamedTuple):
    sequence: int
    vector: int
    registers: dict[str, int]


class X86InterruptWatchdog:
    """
    Use qemu interrupt logging, to wait for specific events and
    detect kernel panics.

    The monitor "log int" output is streamed through a pipe into a reader
    thread, which parses complete interrupt records as they arrive.
    `wait_until` blocks on a condition variable instead of polling a file.

    This only works on x86: the parser relies on x86's `log int` record
    layout, which includes a full register dump terminated by `EFER`.
    Other architectures do not emit an equivalent register dump here.

    One can wait for an interrupt by passing an interrupt number and a set
    of registers to `wait_until`. If the qemu process dies, the pipe reaches
    EOF and the wait terminates with `Status.STOPPED`.

    Note, that interrupt logs contain some interesting metadata, that one
    could collect in here.
    """

    #: Retain a short backlog for interrupts that arrive just before a wait.
    _MAX_BACKLOG = 2048

    _RECORD_START = re.compile(r"^\s*\d+:\s+v=([0-9a-fA-F]+)\b")
    _REGISTER_LINE = re.compile(r"^[A-Z][A-Z0-9]*\s*=")
    # qemu's x86 CPU dump ends with EFER, so the record is complete here.
    _RECORD_END = re.compile(r"^EFER\s*=")

    class Status(Enum):
        """Status of the interrupt watchdog."""

        OK = 1
        TIMEOUT = 2
        STOPPED = 3

    def __init__(self, qemu_interface: QemuInterface, log_fd: int):
        self.logger = qemu_interface.logger
        self.qemu_interface = qemu_interface

        self._log_fd = log_fd
        self._records: deque[_InterruptRecord] = deque(maxlen=self._MAX_BACKLOG)
        self._sequence = 0
        self._condition = threading.Condition()

        self._current_vector: int | None = None
        self._current_registers: dict[str, int] = {}

        self._reader: threading.Thread | None = None
        self._stop = threading.Event()
        self._eof = False
        self._closed = False
        self._last_progress = time.monotonic()

    def start(self) -> None:
        """Start logging interrupts and streaming them into the watchdog."""
        if self._reader is not None:
            return

        self._reader = threading.Thread(
            target=self._read_loop, name="x86-interrupt-watchdog", daemon=True
        )
        self._reader.start()
        self.qemu_interface.monitor_command("log int\n")

    def stop(self) -> None:
        """Stop logging interrupts and tear down the reader thread."""
        if self._closed:
            return
        self._closed = True

        self.qemu_interface.monitor_command("log none\n")
        self._stop.set()
        if self._reader is not None:
            self._reader.join()
        os.close(self._log_fd)

    def _read_loop(self) -> None:
        buffer = b""
        try:
            while not self._stop.is_set():
                readable, _, _ = select.select([self._log_fd], [], [], 0.1)
                if not readable:
                    continue

                chunk = os.read(self._log_fd, 65536)
                if not chunk:
                    break

                with self._condition:
                    self._last_progress = time.monotonic()

                buffer += chunk
                parts = buffer.split(b"\n")
                buffer = parts.pop()
                for raw_line in parts:
                    self._consume_line(raw_line.decode("utf-8", "replace").rstrip("\r"))
        except OSError:
            if not self._stop.is_set():
                self.logger.exception("Failed to read qemu interrupt log")
        finally:
            with self._condition:
                self._eof = True
                self._condition.notify_all()

    def _consume_line(self, line: str) -> None:
        start = self._RECORD_START.match(line)
        if start:
            self._finish_record()
            self._current_vector = int(start.group(1), 16)
            self._current_registers = {}
            return

        if self._current_vector is None:
            return

        if self._REGISTER_LINE.match(line):
            self._current_registers.update(self.parse_interrupt(line))
            if self._RECORD_END.match(line):
                self._finish_record()
        else:
            self._finish_record()

    def _finish_record(self) -> None:
        vector = self._current_vector
        if vector is None:
            return

        registers = self._current_registers
        self._current_vector = None
        self._current_registers = {}

        with self._condition:
            self._sequence += 1
            self._records.append(_InterruptRecord(self._sequence, vector, registers))
            self._condition.notify_all()

    def _debug_log_size(self) -> int:
        """Return the current size of the debug log, or 0 if it is missing."""
        try:
            return self.qemu_interface.log_file.stat().st_size
        except OSError:
            return 0

    def wait_until(
        self,
        int_num: int,
        int_regs: dict[str, int],
        timeout: float,
        *,
        stall_timeout: float | None = None,
    ) -> Status:
        """
        Block until we find an interrupt, that matches `int_num` and `int_regs`.
        If `int_regs` is empty it will match the first interrupt with `int_num`.
        """
        deadline = time.monotonic() + timeout
        last_seen = 0

        with self._condition:
            debug_log_size = self._debug_log_size()

            while True:
                for record in self._records:
                    if record.sequence <= last_seen:
                        continue
                    if record.vector == int_num and self.match_registers(
                        int_regs, record.registers
                    ):
                        self._records.clear()
                        return self.Status.OK

                if self._records:
                    last_seen = self._records[-1].sequence

                if self._eof:
                    self._records.clear()
                    return self.Status.STOPPED

                now = time.monotonic()

                current_debug_log_size = self._debug_log_size()
                if current_debug_log_size != debug_log_size:
                    debug_log_size = current_debug_log_size
                    self._last_progress = now

                remaining = deadline - now
                if remaining <= 0:
                    self._records.clear()
                    self.logger.error(f"Timeout! {int_num}: {int_regs}")
                    return self.Status.TIMEOUT

                if stall_timeout is not None:
                    stall_remaining = self._last_progress + stall_timeout - now
                    if stall_remaining <= 0:
                        self._records.clear()
                        self.logger.error(
                            "Interrupts stopped for %.1fs... Panic?", stall_timeout
                        )
                        return self.Status.STOPPED
                    remaining = min(remaining, stall_remaining)

                self._condition.wait(remaining)

    @staticmethod
    def parse_interrupt(interrupt: str) -> dict[str, int]:
        """
        This function parses the registers of an interrupt into a dict,
        where the key is the name of the register and
        the value is the register state.

        Example Interrupt:
        RAX=0000000000000004 RBX=0000000000000001 RCX=00007ffffffffd50...
             ...
        CR0=80010013 CR2=0000000008008000 CR3=00000000003f0000 CR4=00000220
             ...
        CCS=0000000000000020 CCD=00007ffffffffd20 CCO=SUBQ
        EFER=0000000000000d00

        The above will become {'RAX': 0x4, 'RBX': 0x1, ...}.
        """
        regs = {}
        for register in interrupt.split(" "):
            if not register or "=" not in register or register[-1] == "=":
                continue
            key, val = register.split("=")[:2]
            if not key or not val:
                continue
            try:
                regs[key] = int(val, 16)
            except ValueError:
                continue
        return regs

    @staticmethod
    def match_registers(search_regs: dict[str, int], int_regs: dict[str, int]) -> bool:
        """
        Check whether all register values in search_regs match with
        the values in int_regs.
        Registers, that are not present in search_regs will be ignored.
        """
        for reg, val in int_regs.items():
            if reg not in search_regs.keys():
                continue
            if search_regs[reg] != val:
                return False
        return True
