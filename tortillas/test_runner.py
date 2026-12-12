"""This modules contains the top level interface for running tests."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from itertools import zip_longest
from pathlib import Path
from typing import Callable, override

from .constants import INT_SYSCALL, QEMU_VMSTATE_TAG, SWEB_BUILD_DIR, TEST_RUN_DIR
from .log_analyzer import LogAnalyzer, TestResult, TestStatus
from .log_parser import LogParser
from .progress_bar import ProgressBar
from .qemu_interface import QemuInterface, X86InterruptWatchdog
from .test_specification import TestSpec
from .tortillas_config import TortillasConfig
from .utils import auto_thread_count, get_logger


class TestRun:
    """
    A wrapper around TestSpec and TestResult, that represents a test run.
    """

    def __init__(self, test_spec: TestSpec, num: int, config: TortillasConfig):
        self.name = test_spec.test_name
        self.run_number = num
        self.spec = test_spec

        self.logger = get_logger(repr(self), prefix=True)

        self.config = config
        self.result = TestResult(TestStatus.NOT_RUN)

        tmp_dir_name = repr(self).lower().replace(" ", "-")
        self.tmp_dir = TEST_RUN_DIR / tmp_dir_name

    def analyze(self, ir_watchdog_status: X86InterruptWatchdog.Status) -> None:
        """
        Call this to parse and analyze the logfile of this test run.
        """
        parser = LogParser(
            log_file_path=self.tmp_dir / "out.log", config=self.config.analyze
        )

        analyzer = LogAnalyzer(test_spec=self.spec, config=self.config.analyze)

        self.logger.info("Analyzing test result")
        self.result = analyzer.analyze(parser.parse(), ir_watchdog_status)

    def reset(self) -> None:
        """
        This resets the TestResult, in order for the TestRun, to be ran again.
        """
        self.result = TestResult(TestStatus.NOT_RUN)

    @override
    def __eq__(self, other: object) -> bool:
        if isinstance(other, TestRun):
            return self.name == other.name
        return NotImplemented

    @override
    def __repr__(self) -> str:
        ret = self.name
        if self.run_number:
            ret += f" Run {self.run_number}"
        return ret


class TestRunner:
    """
    Facilitates the creation of a qemu snapshot and
    the execution of all test runs.

    Also provides a summary of all test runs via `get_markdown_test_summary`.
    """

    def __init__(
        self,
        specs: list[TestSpec],
        repeat: int,
        architecture: str,
        config: TortillasConfig,
        progress_bar: ProgressBar,
    ):
        self.logger = get_logger("global")

        self.architecture = architecture
        self.progress_bar = progress_bar
        self.config = config

        self.test_runs = [
            TestRun(spec, num, config)
            for spec in specs
            if not spec.disabled
            for num in range(repeat)
        ]

        self.disabled_specs = [spec for spec in specs if spec.disabled]

        if repeat > 1:
            self.test_runs.sort(key=(lambda test: test.run_number))

        self.success = False

        self.logger.info("Registered tests:")
        for test in self.test_runs:
            self.logger.info(f"- {repr(test)}")
        self.logger.info("")

    def _resolve_thread_count(self) -> int:
        """
        Resolve the configured thread count. `0` = auto mode.
        """
        configured = self.config.threads

        if configured > 0:
            return configured

        if configured == 0:
            return auto_thread_count(len(self.test_runs))

        raise ValueError(
            f"Invalid threads value: {configured}. Use 0 for auto or a positive number."
        )

    def start(self) -> None:
        """Start test execution."""
        test_queue = list(self.test_runs[::-1])
        running_tests: dict[str, threading.Thread] = {}
        lock = threading.Lock()

        thread_count = self._resolve_thread_count()
        self.logger.info(
            f"Using {thread_count} worker threads "
            f"(configured: {self.config.threads}, test runs: {len(self.test_runs)})"
        )

        self.progress_bar.create_counters(len(self.test_runs))
        counters = self.progress_bar.Counter

        def thread_callback(test_run: TestRun) -> None:
            """
            Removes `test_run` from `running_tests`,
            updates the progress bar and handles retry.
            """
            retry = test_run.result.retry
            errors = list(test_run.result.errors)
            counter = counters.FAIL

            with lock:
                running_tests.pop(repr(test_run))

                if retry:
                    test_run.reset()
                    test_queue.append(test_run)
                elif test_run.result.status == TestStatus.SUCCESS:
                    counter = counters.SUCCESS

            if retry:
                test_logger = get_logger(repr(test_run), prefix=True)
                test_logger.info("Retrying test")

                if errors:
                    test_logger.info("\n".join(errors))

                self.progress_bar.update_counter(
                    self.progress_bar.Counter.RUNNING, incr=-1
                )
                return

            self.progress_bar.update_counter(counter, from_counter=counters.RUNNING)

        def run_test(test_queue: list[TestRun]) -> None:
            """
            Run a single test in a dedicated thread,
            by popping a test run from `test_queue` and passing it to `_run`.
            """
            with lock:
                if not test_queue:
                    return
                test = test_queue.pop()

                thread = threading.Thread(
                    target=_run,
                    args=[test, self.architecture, self.config, thread_callback],
                )

                running_tests[repr(test)] = thread
                thread.start()

            self.progress_bar.update_counter(self.progress_bar.Counter.RUNNING)

        # Run all the tests
        for _ in range(thread_count):
            if test_queue:
                run_test(test_queue)

        while test_queue or running_tests:
            self.progress_bar.refresh()

            if not test_queue:
                # Probably waiting for a test timeout -> wait longer.
                time.sleep(1)
                continue

            if len(running_tests) < thread_count:
                run_test(test_queue)

            time.sleep(0.0001)  # Basically yield
        # Testing finished

        self.success = self.all_tests_successful()

    def all_tests_successful(self) -> bool:
        """Return True only if every registered test run succeeded."""
        return not any(
            test_run.result.status
            in (
                TestStatus.FAILED,
                TestStatus.PANIC,
                TestStatus.TIMEOUT,
                TestStatus.NOT_RUN,
            )
            for test_run in self.test_runs
        )

    def create_snapshot(self) -> None:
        """
        Create a Redirect-on-Write snapshot, of the original qcow2 image and
        use `savevm`, to snapshot the vm state.
        """
        _create_snapshot(self.architecture, QEMU_VMSTATE_TAG, self.config)

    def get_markdown_test_summary(self) -> str:
        """
        Get a simple summary of all test runs.
        The summary contains table of tests with their run status and
        a summary of all errors that occurred.
        """

        def sanitize_cell(value: str) -> str:
            return value.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ")

        def markdown_table_row(cells: list[str], widths: list[int]) -> str:
            padded = [
                f" {cell:<{width}} " for cell, width in zip(cells, widths, strict=True)
            ]
            return "|" + "|".join(padded) + "|\n"

        def markdown_table_delim(widths: list[int]) -> str:
            dashes = [f" {'-' * width} " for width in widths]
            return "|" + "|".join(dashes) + "|\n"

        ordered_runs = sorted(self.test_runs, key=repr)
        ordered_runs.sort(key=lambda test: test.result.status.value)

        header = ["Test run", "Result"]
        rows: list[list[str]] = [
            [sanitize_cell(spec.test_name), sanitize_cell(TestStatus.DISABLED.name)]
            for spec in self.disabled_specs
        ]
        for run in ordered_runs:
            rows.append(
                [sanitize_cell(repr(run)), sanitize_cell(run.result.status.name)]
            )

        all_rows = [header, *rows]
        col_count = max((len(r) for r in all_rows), default=len(header))

        normalized_rows = [
            [*(sanitize_cell(c) for c in r), *[""] * (col_count - len(r))]
            for r in all_rows
        ]

        min_widths = [38, 18]
        widths: list[int] = []
        for col_idx, row_cells in enumerate(
            zip_longest(*normalized_rows, fillvalue="")
        ):
            base_min = min_widths[col_idx] if col_idx < len(min_widths) else 3
            max_cell_len = max((len(c) for c in row_cells), default=0)
            widths.append(max(base_min, max_cell_len))

        summary = markdown_table_row(normalized_rows[0], widths)
        summary += markdown_table_delim(widths)
        for row in normalized_rows[1:]:
            summary += markdown_table_row(row, widths)

        if not self.success:
            failed_runs = (
                run
                for run in ordered_runs
                if run.result.status
                in (TestStatus.FAILED, TestStatus.PANIC, TestStatus.TIMEOUT)
            )

            summary += "\n\n"
            summary += "## Errors\n\n"

            for run in failed_runs:
                summary += f"### {repr(run)} - {run.tmp_dir}/out.log\n\n"
                for error in run.result.errors:
                    cleaned_error = error.strip()
                    if "```" in cleaned_error:
                        summary += f"{cleaned_error}\n"
                    else:
                        summary += f"- {cleaned_error}\n"
                summary += "\n"

        (SWEB_BUILD_DIR / "tortillas_summary.md").write_text(summary)

        return summary


def _create_snapshot(architecture: str, label: str, config: TortillasConfig) -> None:
    log = get_logger("Create snapshot", prefix=True)

    log.info("Booting SWEB")
    return_reg = "RAX"
    if architecture == "x86_32":
        return_reg = "EAX"

    tmp_dir = TEST_RUN_DIR / "snapshot"
    _clean_tmp_dir(tmp_dir)

    snapshot_qcow2_path = tmp_dir / "SWEB.qcow2"

    subprocess.run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-F",
            "qcow2",
            "-b",
            str(SWEB_BUILD_DIR / "SWEB.qcow2"),
            str(snapshot_qcow2_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )

    bootup_error = False
    with QemuInterface(
        tmp_dir=tmp_dir, qcow2_path=snapshot_qcow2_path, arch=architecture, logger=log
    ) as qemu:
        if not qemu.is_alive():
            sys.exit(1)

        log.debug("Waiting for bootup...")

        # Wait for the interrupt, that singals bootup completion
        status = qemu.interrupt_watchdog.wait_until(
            int_num=INT_SYSCALL,
            int_regs={return_reg: config.sc_tortillas_bootup},
            timeout=config.bootup_timeout_secs,
        )

        if status in (
            X86InterruptWatchdog.Status.TIMEOUT,
            X86InterruptWatchdog.Status.STOPPED,
        ):
            log.info("Boot attempt failed, dumping logfile!")
            bootup_error = True

        else:
            log.info("Successful bootup!")
            time.sleep(0.1)
            qemu.monitor_command(f"savevm {label}\n")

    if bootup_error:
        log.info((tmp_dir / "out.log").read_text())
        sys.exit(1)

    subprocess.run(
        ["cp", snapshot_qcow2_path, f"{TEST_RUN_DIR}/SWEB-snapshot.qcow2"], check=True
    )


def _run(
    test: TestRun,
    architecture: str,
    config: TortillasConfig,
    callback: Callable[["TestRun"], None] | None = None,
) -> None:
    try:
        _run_test(test, architecture, config)
    except Exception as exc:
        test.result.status = TestStatus.FAILED
        test.result.errors.append(f"Unhandled error: {exc}")
    finally:
        if callback:
            callback(test)


def _run_test(test: TestRun, architecture: str, config: TortillasConfig) -> None:
    log = test.logger

    return_reg = "RAX"
    if architecture == "x86_32":
        return_reg = "EAX"

    tmp_dir = test.tmp_dir
    _clean_tmp_dir(tmp_dir)

    log.debug(f"Copying SWEB-snapshot.qcow2 to {tmp_dir}")

    snapshot_path = tmp_dir / "SWEB-snapshot.qcow2"
    subprocess.run(
        ["cp", str(TEST_RUN_DIR / "SWEB-snapshot.qcow2"), snapshot_path], check=True
    )

    log.debug(f"Starting qemu snapshot {QEMU_VMSTATE_TAG} (arch={architecture})")

    status: X86InterruptWatchdog.Status

    with QemuInterface(
        tmp_dir=tmp_dir,
        qcow2_path=snapshot_path,
        arch=architecture,
        logger=log,
        vmstate=QEMU_VMSTATE_TAG,
    ) as qemu:
        if not qemu.is_alive():
            test.result.retry = True
            return

        log.info("Starting test execution")
        qemu.sweb_input(f"{test.name}.sweb\n")

        timeout = config.default_test_timeout_secs
        # Overwrite timeout if the TestSpec contains a timeout
        if test.spec.timeout:
            timeout = test.spec.timeout

        # Wait for the interrupt, that signals program completion
        status = qemu.interrupt_watchdog.wait_until(
            int_num=INT_SYSCALL,
            int_regs={return_reg: config.sc_tortillas_finished},
            timeout=timeout,
        )

        # Wait a bit for cleanup and debug output to be flushed
        time.sleep(1)
        # analyze before exiting the shell, to keep exit codes intact
        test.analyze(status)

        # exit the shell, so files are written to the qcow2 image
        qemu.sweb_input("exit\n")
        time.sleep(1)

    log.info("Done!")


def _clean_tmp_dir(tmp_dir: Path) -> None:
    if tmp_dir.is_dir():
        subprocess.run(f"rm {tmp_dir}/*", shell=True)
    else:
        subprocess.run(["mkdir", str(tmp_dir)], check=True)
