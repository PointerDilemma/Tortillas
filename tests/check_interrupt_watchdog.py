import logging
import os
import sys
import time
from pathlib import Path
from typing import cast

import pytest

from tortillas.qemu_interface import QemuInterface, X86InterruptWatchdog

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="watchdog reads QEMU logs via POSIX pipes (select/os.pipe)",
)


class _FakeQemu:
    def __init__(self) -> None:
        self.logger = logging.getLogger("test interrupt watchdog")
        self.log_file = Path(os.devnull)
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive

    def monitor_command(self, command: str) -> None:
        pass


def _watchdog() -> tuple[X86InterruptWatchdog, int]:
    """Create a watchdog reading from a pipe, plus the pipe's write end."""
    read_fd, write_fd = os.pipe()
    watchdog = X86InterruptWatchdog(cast(QemuInterface, _FakeQemu()), read_fd)
    watchdog.start()
    return watchdog, write_fd


def _close(watchdog: X86InterruptWatchdog, write_fd: int) -> None:
    watchdog.stop()
    try:
        os.close(write_fd)
    except OSError:
        pass


def test_silent_interrupt_log_times_out() -> None:
    watchdog, write_fd = _watchdog()
    try:
        status = watchdog.wait_until(int_num=0x80, int_regs={"RAX": 1337}, timeout=0.2)
    finally:
        _close(watchdog, write_fd)

    assert status == X86InterruptWatchdog.Status.TIMEOUT


def test_pipe_eof_stops_waiting() -> None:
    watchdog, write_fd = _watchdog()
    os.close(write_fd)
    try:
        status = watchdog.wait_until(int_num=0x80, int_regs={"RAX": 1337}, timeout=0.2)
    finally:
        _close(watchdog, write_fd)

    assert status == X86InterruptWatchdog.Status.STOPPED


def test_matching_interrupt_is_found() -> None:
    watchdog, write_fd = _watchdog()
    try:
        os.write(
            write_fd,
            b"     0: v=80\nRAX=0000000000000539 RBX=0000000000000000\n"
            b"EFER=0000000000000000\n",
        )

        status = watchdog.wait_until(int_num=0x80, int_regs={"RAX": 0x539}, timeout=1)

        assert status == X86InterruptWatchdog.Status.OK
    finally:
        _close(watchdog, write_fd)


def test_x86_32_record_is_found() -> None:
    watchdog, write_fd = _watchdog()
    try:
        os.write(
            write_fd,
            b"     0: v=80 (INT) e=0000 i=1 cpl=0 IP=0008:00100000 "
            b"pc=00100000 SP=0010:00000000 EAX=00000000\n"
            b"EAX=00000539 EBX=00000000 ECX=00000000 EDX=00000000\n"
            b"EFER=0000000000000000\n",
        )

        status = watchdog.wait_until(int_num=0x80, int_regs={"EAX": 0x539}, timeout=1)

        assert status == X86InterruptWatchdog.Status.OK
    finally:
        _close(watchdog, write_fd)


def test_interrupt_that_arrived_before_wait_is_found() -> None:
    watchdog, write_fd = _watchdog()
    try:
        os.write(
            write_fd, b"     0: v=80\nRAX=0000000000000539\nEFER=0000000000000000\n"
        )
        time.sleep(0.05)

        status = watchdog.wait_until(int_num=0x80, int_regs={"RAX": 0x539}, timeout=0.2)

        assert status == X86InterruptWatchdog.Status.OK
    finally:
        _close(watchdog, write_fd)


def test_record_split_across_reads_is_found() -> None:
    watchdog, write_fd = _watchdog()
    try:
        os.write(write_fd, b"     0: v=80\nRAX=00000000000005")
        time.sleep(0.05)
        os.write(write_fd, b"39\nEFER=0000000000000000\n")

        status = watchdog.wait_until(int_num=0x80, int_regs={"RAX": 0x539}, timeout=1)

        assert status == X86InterruptWatchdog.Status.OK
    finally:
        _close(watchdog, write_fd)


def test_interrupt_number_is_matched_exactly() -> None:
    watchdog, write_fd = _watchdog()
    try:
        # v=800 must not match a search for interrupt 0x80.
        os.write(
            write_fd, b"     0: v=800\nRAX=0000000000000539\nEFER=0000000000000000\n"
        )

        status = watchdog.wait_until(int_num=0x80, int_regs={"RAX": 0x539}, timeout=0.2)

        assert status == X86InterruptWatchdog.Status.TIMEOUT
    finally:
        _close(watchdog, write_fd)


def test_matching_interrupt_beats_stall_detection() -> None:
    watchdog, write_fd = _watchdog()
    try:
        os.write(
            write_fd,
            b"     0: v=80\nRAX=0000000000000539 RBX=0000000000000000\n"
            b"EFER=0000000000000000\n",
        )
        time.sleep(0.05)

        status = watchdog.wait_until(
            int_num=0x80,
            int_regs={"RAX": 0x539},
            timeout=0.2,
            stall_timeout=0.1,
        )

        assert status == X86InterruptWatchdog.Status.OK
    finally:
        _close(watchdog, write_fd)


def test_stall_detection_aborts_before_timeout() -> None:
    watchdog, write_fd = _watchdog()

    start = time.monotonic()
    try:
        status = watchdog.wait_until(
            int_num=0x80,
            int_regs={"RAX": 1338},
            timeout=5.0,
            stall_timeout=0.1,
        )
    finally:
        _close(watchdog, write_fd)

    elapsed = time.monotonic() - start

    assert status == X86InterruptWatchdog.Status.STOPPED
    assert elapsed < 5.0
