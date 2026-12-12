"""This modules contains the top level interface for running tests."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import threading
import time
from itertools import zip_longest
from pathlib import Path
from typing import Callable, override

from .constants import (
    COMPLETION_MARKER_POLL_INTERVAL_SECS,
    COMPLETION_MARKER_TIMEOUT_SECS,
    INT_SYSCALL,
    MAX_RETRY_ATTEMPTS,
    QEMU_SHUTDOWN_TIMEOUT_SECS,
    QEMU_VMSTATE_TAG,
    STALL_TIMEOUT_SECS,
    SWEB_BUILD_DIR,
    TEST_RUN_DIR,
    WORKER_JOIN_TIMEOUT_SECS,
)
from .log_analyzer import LogAnalyzer, TestResult, TestStatus
from .log_parser import LogParser
from .progress_bar import ProgressBar
from .qemu_interface import QemuInterface, X86InterruptWatchdog
from .test_specification import TestSpec
from .tortillas_config import TortillasConfig
from .utils import auto_thread_count, escape_ansi, get_logger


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
        # Only used by the legacy/unsafe `retry` analyze mode.
        self.retry_count = 0
        self.completion_marker = _completion_marker_pattern(
            config.sc_tortillas_finished
        )

        self._qemu: QemuInterface | None = None
        self._qemu_lock = threading.Lock()

        tmp_dir_name = "run-" + repr(self).lower().replace(" ", "-")
        self.tmp_dir = TEST_RUN_DIR / tmp_dir_name

    def analyze(self, ir_watchdog_status: X86InterruptWatchdog.Status) -> None:
        """
        Call this to parse and analyze the logfile of this test run.
        """
        parser = LogParser(
            log_file_path=self.tmp_dir / "out.log",
            config=self.config.analyze,
            end_marker=self.completion_marker,
        )

        analyzer = LogAnalyzer(test_spec=self.spec, config=self.config.analyze)

        self.logger.info("Analyzing test result")
        self.result = analyzer.analyze(parser.parse(), ir_watchdog_status)

    def wait_for_completion(self, start_offset: int, timeout: float) -> bool:
        """
        Wait until the guest wrote the finished-syscall marker to `out.log`.
        """
        return _wait_for_completion_marker(
            self.tmp_dir / "out.log",
            self.completion_marker,
            start_offset,
            timeout,
        )

    def reset(self) -> None:
        """
        Reset the TestResult, so the run can be executed again.

        Only used by the legacy/unsafe `retry` analyze mode.
        """
        self.result = TestResult(TestStatus.NOT_RUN)

    def set_qemu(self, qemu: QemuInterface | None) -> None:
        """Remember the active qemu process, so shutdown can stop it."""
        with self._qemu_lock:
            self._qemu = qemu

    def terminate_qemu(self) -> None:
        """
        Stop the qemu process of this run without waiting forever.
        """
        with self._qemu_lock:
            qemu = self._qemu

        if qemu is None:
            return

        process = getattr(qemu, "process", None)
        if process is None or process.poll() is not None:
            return

        try:
            if qemu.is_alive():
                qemu.monitor_command("quit\n")
        except Exception:  # noqa: BLE001 - best effort shutdown
            self.logger.debug("Failed to send quit to qemu", exc_info=True)

        try:
            process.wait(timeout=QEMU_SHUTDOWN_TIMEOUT_SECS)
            return
        except subprocess.TimeoutExpired:
            pass

        self.logger.warning("Qemu did not quit in time, terminating it")

        try:
            process.terminate()
            process.wait(timeout=QEMU_SHUTDOWN_TIMEOUT_SECS)
            return
        except (subprocess.TimeoutExpired, OSError):
            pass

        self.logger.warning("Qemu did not terminate in time, killing it")

        try:
            process.kill()
            process.wait(timeout=QEMU_SHUTDOWN_TIMEOUT_SECS)
        except (subprocess.TimeoutExpired, OSError):
            self.logger.error("Qemu could not be killed")

    @override
    def __eq__(self, other: object) -> bool:
        if isinstance(other, TestRun):
            return self.name == other.name and self.run_number == other.run_number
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

        self.test_runs: list[TestRun] = []
        used_tmp_dirs: set[str] = set()
        for spec in specs:
            if spec.disabled:
                continue
            for num in range(repeat):
                test_run = TestRun(spec, num, config)
                base_name = test_run.tmp_dir.name

                name = base_name
                suffix = 1
                while name in used_tmp_dirs:
                    name = f"{base_name}-{suffix}"
                    suffix += 1
                used_tmp_dirs.add(name)
                test_run.tmp_dir = TEST_RUN_DIR / name

                self.test_runs.append(test_run)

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
        running_tests: set[int] = set()
        threads: list[tuple[threading.Thread, TestRun]] = []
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
            if test_run.result.retry:
                errors = list(test_run.result.errors)

                if test_run.retry_count < MAX_RETRY_ATTEMPTS:
                    test_run.retry_count += 1
                    test_run.reset()

                    with lock:
                        test_queue.append(test_run)
                        running_tests.discard(id(test_run))

                    test_logger = get_logger(repr(test_run), prefix=True)
                    test_logger.warning(
                        "Retrying test (unsafe legacy `retry` mode, attempt %d/%d)",
                        test_run.retry_count,
                        MAX_RETRY_ATTEMPTS,
                    )
                    if errors:
                        test_logger.warning("\n".join(errors))

                    self.progress_bar.update_counter(counters.RUNNING, incr=-1)
                    return

                test_run.result.retry = False
                test_run.result.add_errors(
                    [
                        f"Retry limit ({MAX_RETRY_ATTEMPTS}) reached; "
                        "legacy `retry` mode is unsafe"
                    ],
                    status=TestStatus.FAILED,
                )

            counter = (
                counters.SUCCESS
                if test_run.result.status is TestStatus.SUCCESS
                else counters.FAIL
            )
            try:
                self.progress_bar.update_counter(counter, from_counter=counters.RUNNING)
            finally:
                with lock:
                    running_tests.discard(id(test_run))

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
                    daemon=True,
                )

                running_tests.add(id(test))

                self.progress_bar.update_counter(self.progress_bar.Counter.RUNNING)
                try:
                    thread.start()
                except RuntimeError as exc:
                    # Fail to not leave the run without a result.
                    running_tests.discard(id(test))
                    test.result.status = TestStatus.FAILED
                    test.result.errors.append(f"Could not start worker thread: {exc}")
                    self.progress_bar.update_counter(
                        counters.FAIL, from_counter=counters.RUNNING
                    )
                    return

                threads.append((thread, test))

        # Run all the tests
        interrupted = False
        try:
            for _ in range(thread_count):
                if test_queue:
                    run_test(test_queue)

            while test_queue or running_tests:
                self.progress_bar.refresh()

                if not test_queue:
                    # Probably waiting for a long-running test -> do not spin.
                    time.sleep(0.1)
                    continue

                if len(running_tests) < thread_count:
                    run_test(test_queue)

                time.sleep(0.01)  # Basically yield
        except KeyboardInterrupt:
            interrupted = True
            self.logger.error("Interrupted, stopping all running tests")
        finally:
            self._stop_workers(threads)

        if interrupted:
            for test in self.test_runs:
                if test.result.status is TestStatus.NOT_RUN:
                    test.result.status = TestStatus.FAILED
                    test.result.errors.append(
                        "Interrupted before the test produced a result"
                    )

        self.success = self.all_tests_successful()

    def _stop_workers(self, threads: list[tuple[threading.Thread, TestRun]]) -> None:
        """Join workers, stopping stuck qemu processes if necessary."""
        deadline = time.monotonic() + WORKER_JOIN_TIMEOUT_SECS
        for thread, _ in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

        stuck = [(thread, test) for thread, test in threads if thread.is_alive()]
        if not stuck:
            return

        self.logger.error("Some worker threads did not stop in time")
        for _, test in stuck:
            test.terminate_qemu()

        deadline = time.monotonic() + WORKER_JOIN_TIMEOUT_SECS
        for thread, _ in stuck:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

        for thread, test in stuck:
            if thread.is_alive():
                if test.result.status is TestStatus.NOT_RUN:
                    test.result.status = TestStatus.FAILED
                    test.result.errors.append("Worker thread did not stop in time")
                self.logger.error(f"Worker for {repr(test)} is still running")

    def all_tests_successful(self) -> bool:
        """Return True only if every registered test run succeeded."""
        return all(
            test_run.result.status is TestStatus.SUCCESS for test_run in self.test_runs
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


def _completion_marker_pattern(sc_tortillas_finished: int) -> re.Pattern[bytes]:
    """
    Build the regex for the finished-syscall line in the SWEB debug log.
    """
    return re.compile(
        rb"\[SYSCALL\s*\]\s*Syscall\s+"
        + re.escape(str(sc_tortillas_finished).encode())
        + rb"\s+called with arguments\b"
    )


def _wait_for_completion_marker(
    log_path: Path,
    marker: re.Pattern[bytes],
    start_offset: int,
    timeout: float,
    *,
    poll_interval: float = COMPLETION_MARKER_POLL_INTERVAL_SECS,
) -> bool:
    """
    Wait until `marker` appears in `log_path` at or after `start_offset`.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    offset = max(0, start_offset)
    tail = b""

    while True:
        try:
            with log_path.open("rb") as log_file:
                log_file.seek(offset)
                chunk = log_file.read()
        except OSError:
            chunk = b""

        if chunk:
            if marker.search(escape_ansi(tail + chunk)):
                return True
            tail = (tail + chunk)[-4096:]
            offset += len(chunk)

        if time.monotonic() >= deadline:
            return False

        time.sleep(poll_interval)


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

    shutil.copyfile(snapshot_qcow2_path, TEST_RUN_DIR / "SWEB-snapshot.qcow2")


def _run(
    test: TestRun,
    architecture: str,
    config: TortillasConfig,
    callback: Callable[["TestRun"], None] | None = None,
) -> None:
    try:
        _run_test(test, architecture, config)
    except Exception as exc:
        if test.result.status is TestStatus.NOT_RUN:
            # The run never produced a result, so it must be a failure.
            test.result.status = TestStatus.FAILED
            test.result.errors.append(f"Unhandled error: {exc}")
        else:
            test.logger.warning("Error during teardown: %s", exc)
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
    shutil.copyfile(TEST_RUN_DIR / "SWEB-snapshot.qcow2", snapshot_path)

    log.debug(f"Starting qemu snapshot {QEMU_VMSTATE_TAG} (arch={architecture})")

    status: X86InterruptWatchdog.Status

    with QemuInterface(
        tmp_dir=tmp_dir,
        qcow2_path=snapshot_path,
        arch=architecture,
        logger=log,
        vmstate=QEMU_VMSTATE_TAG,
    ) as qemu:
        test.set_qemu(qemu)
        if not qemu.is_alive():
            test.result.status = TestStatus.FAILED
            test.result.errors.append("QEMU did not start")
            return

        out_log = tmp_dir / "out.log"
        try:
            start_offset = out_log.stat().st_size
        except OSError:
            start_offset = 0

        log.info("Starting test execution")
        qemu.sweb_input(f"{test.name}.sweb\n")

        timeout = config.default_test_timeout_secs
        # Overwrite timeout if the TestSpec contains a timeout
        if test.spec.timeout:
            timeout = test.spec.timeout

        # Wait for the interrupt, that signals program completion
        # or abort early if interrupts stop (panic, etc.).
        stall_timeout = None if test.spec.expect_timeout else STALL_TIMEOUT_SECS
        status = qemu.interrupt_watchdog.wait_until(
            int_num=INT_SYSCALL,
            int_regs={return_reg: config.sc_tortillas_finished},
            timeout=timeout,
            stall_timeout=stall_timeout,
        )

        if status is X86InterruptWatchdog.Status.STOPPED and test.wait_for_completion(
            start_offset, 0.0
        ):
            log.info("Stopped but treating the run as completed")
            status = X86InterruptWatchdog.Status.OK

        log_synchronized = True
        if status == qemu.interrupt_watchdog.Status.OK:
            log_synchronized = test.wait_for_completion(
                start_offset, COMPLETION_MARKER_TIMEOUT_SECS
            )

        # analyze before exiting the shell, to keep exit codes intact
        test.analyze(status)

        if not log_synchronized:
            if test.result.status is TestStatus.SUCCESS:
                test.result.status = TestStatus.FAILED
            test.result.errors.append(
                "Log synchronization failed: out.log never reached the "
                f"sc_tortillas_finished={config.sc_tortillas_finished} "
                f"marker after {COMPLETION_MARKER_TIMEOUT_SECS:.1f}s"
            )

        # exit the shell, so files are written to the qcow2 image
        # skip it when already stopped (panic or dead qemu).
        if status is not X86InterruptWatchdog.Status.STOPPED:
            qemu.sweb_input("exit\n")

    test.set_qemu(None)
    log.info("Done!")


def _clean_tmp_dir(tmp_dir: Path) -> None:
    """Remove and recreate a run directory, including hidden files."""
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)

    tmp_dir.mkdir(parents=True)
