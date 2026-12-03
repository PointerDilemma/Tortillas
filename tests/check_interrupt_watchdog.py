import logging
from pathlib import Path
from typing import cast

from tortillas.qemu_interface import InterruptWatchdog, QemuInterface


class _FakeQemu:
    def __init__(self, int_log_file: Path) -> None:
        self.logger = logging.getLogger("test interrupt watchdog")
        self.int_log_file = int_log_file
        self.alive = True

    def is_alive(self) -> bool:
        return self.alive


def _watchdog(tmp_path: Path) -> InterruptWatchdog:
    log_file = tmp_path / "int.log"
    log_file.touch()
    watchdog = InterruptWatchdog(cast(QemuInterface, _FakeQemu(log_file)))
    watchdog.sleep_time = 0.01
    return watchdog


def test_silent_interrupt_log_times_out(tmp_path: Path) -> None:
    watchdog = _watchdog(tmp_path)

    status = watchdog.wait_until(int_num=80, int_regs={"RAX": 1337}, timeout=0.2)

    assert status == InterruptWatchdog.Status.TIMEOUT


def test_dead_qemu_stops_waiting(tmp_path: Path) -> None:
    watchdog = _watchdog(tmp_path)
    cast(_FakeQemu, watchdog.qemu_interface).alive = False

    status = watchdog.wait_until(int_num=80, int_regs={"RAX": 1337}, timeout=0.2)

    assert status == InterruptWatchdog.Status.STOPPED


def test_matching_interrupt_is_found(tmp_path: Path) -> None:
    watchdog = _watchdog(tmp_path)
    watchdog.interrupt_logfile.write_text(
        "v=80\nRAX=0000000000000539 RBX=0000000000000000\n"
    )

    status = watchdog.wait_until(int_num=80, int_regs={"RAX": 0x539}, timeout=0.2)

    assert status == InterruptWatchdog.Status.OK
