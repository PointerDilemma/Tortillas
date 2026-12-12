import subprocess
from typing import cast

import pytest

from tortillas import qemu_interface
from tortillas.qemu_interface import _wait_for_qemu_exit
from tortillas.utils import get_logger


class _FakeProcess:
    def __init__(self, timeouts: int) -> None:
        self.timeouts = timeouts
        self.waited = 0
        self.killed = False

    def wait(self, timeout: float | None = None) -> int:
        self.waited += 1
        if self.timeouts:
            self.timeouts -= 1
            raise subprocess.TimeoutExpired(["qemu"], timeout or 0.0)
        return 0

    def kill(self) -> None:
        self.killed = True


def _wait(process: _FakeProcess) -> None:
    _wait_for_qemu_exit(
        cast(subprocess.Popen[bytes], process), get_logger("qemu-shutdown-test")
    )


def test_wait_for_qemu_exit_returns_when_qemu_exits() -> None:
    process = _FakeProcess(timeouts=0)

    _wait(process)

    assert process.waited == 1
    assert process.killed is False


def test_wait_for_qemu_exit_kills_hung_qemu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(qemu_interface, "QEMU_SHUTDOWN_TIMEOUT_SECS", 0.0)
    process = _FakeProcess(timeouts=1)

    _wait(process)

    assert process.waited == 2
    assert process.killed is True
