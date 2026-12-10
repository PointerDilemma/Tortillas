import subprocess
from pathlib import Path

import pytest

from tortillas.qemu_interface import QemuInterface, X86InterruptWatchdog

pytestmark = pytest.mark.integration

IMAGE_PATH = Path("/tmp/sweb/SWEB.qcow2")
TEST_RUN_DIR = Path("/tmp/sweb/test")


def _setup() -> None:
    assert IMAGE_PATH.exists()
    if not TEST_RUN_DIR.is_dir():
        TEST_RUN_DIR.mkdir()
    else:
        subprocess.run(f"rm {TEST_RUN_DIR}/*", shell=True)


def test_waiting_for_bootup() -> None:
    _setup()

    with QemuInterface(
        tmp_dir=Path("/tmp/sweb/test"), qcow2_path=Path("/tmp/sweb/SWEB.qcow2")
    ) as qemu:
        res = qemu.interrupt_watchdog.wait_until(
            int_num=0x80, int_regs={"RAX": 1337}, timeout=10
        )

        assert res not in (
            X86InterruptWatchdog.Status.TIMEOUT,
            X86InterruptWatchdog.Status.STOPPED,
        )


def test_timeout() -> None:
    _setup()

    with QemuInterface(
        tmp_dir=Path("/tmp/sweb/test"), qcow2_path=Path("/tmp/sweb/SWEB.qcow2")
    ) as qemu:
        res = qemu.interrupt_watchdog.wait_until(
            int_num=0x80, int_regs={"RAX": 11111}, timeout=10
        )

        assert res == X86InterruptWatchdog.Status.TIMEOUT


def test_run_mult() -> None:
    _setup()

    with QemuInterface(
        tmp_dir=Path("/tmp/sweb/test"), qcow2_path=Path("/tmp/sweb/SWEB.qcow2")
    ) as qemu:
        res = qemu.interrupt_watchdog.wait_until(
            int_num=0x80, int_regs={"RAX": 1337}, timeout=10
        )

        assert res not in (
            X86InterruptWatchdog.Status.TIMEOUT,
            X86InterruptWatchdog.Status.STOPPED,
        )

        qemu.sweb_input("mult.sweb\n")

        res = qemu.interrupt_watchdog.wait_until(
            int_num=0x80, int_regs={"RAX": 1338}, timeout=20
        )

        assert res not in (
            X86InterruptWatchdog.Status.TIMEOUT,
            X86InterruptWatchdog.Status.STOPPED,
        )
