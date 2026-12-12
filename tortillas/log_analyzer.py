"""This modules is used to analyze log data, that was parsed by LogParser."""

from __future__ import annotations

import dataclasses
from enum import Enum

from .constants import TORTILLAS_EXPECT_PREFIX
from .qemu_interface import X86InterruptWatchdog
from .test_specification import TestSpec
from .tortillas_config import AnalyzeConfigEntry


class TestStatus(Enum):
    """Represents the outcome of a test run."""

    PANIC = 1
    FAILED = 2
    TIMEOUT = 3
    SUCCESS = 4
    DISABLED = 5

    NOT_RUN = 99


@dataclasses.dataclass
class TestResult:
    """Represents the result of a test run."""

    status: TestStatus
    errors: list[str] = dataclasses.field(default_factory=list)

    # Legacy/unsafe:
    retry: bool = False

    def _set_status(self, status: TestStatus | None) -> None:
        if not status or self.status == TestStatus.PANIC:
            return

        self.status = status

    def add_errors(self, errors: list[str], status: TestStatus | None = None) -> None:
        """Handle config mode `add_as_error`, set `status`, if supplied."""
        if not errors:
            return

        for error in errors:
            self.errors.append(error)

        self._set_status(status)

    def check_expect_stdout(
        self, logs: list[str], status: TestStatus | None = None
    ) -> None:
        """Handle config mode `expect_stdout`, set `status`, if supplied."""
        missing_output = False

        stdout = [line for line in logs if not line.startswith(TORTILLAS_EXPECT_PREFIX)]

        expect_stdout = (
            line[len(TORTILLAS_EXPECT_PREFIX) - 1 :]
            for line in logs
            if line.startswith(TORTILLAS_EXPECT_PREFIX)
        )

        for expect in expect_stdout:
            if not any((expect.strip() in got for got in stdout)):
                self.errors.append(f"Expected output: {expect}")
                missing_output = True

        if missing_output:
            full_stdout = "".join(line for line in stdout)
            self.errors.append(f"Actual output:\n```\n{full_stdout}\n```")
            self._set_status(status or TestStatus.FAILED)

    def check_exit_codes(
        self,
        exit_codes: list[str],
        expect_exit_codes: list[int],
        status: TestStatus | None = None,
    ) -> None:
        """Handle config mode \'exit_codes\', set `status`, if supplied"""
        if self.status == TestStatus.PANIC:
            return

        if not exit_codes:
            self.errors.append("Missing exit code!")
            self.status = TestStatus.FAILED
            return

        observed_exit_codes: list[int] = []
        for exit_code in exit_codes:
            try:
                observed_exit_codes.append(int(exit_code))
            except ValueError:
                self.errors.append(f"Failed to parse exit code {exit_code}")
                self.status = TestStatus.FAILED
                return

        expected_exit_codes = set(expect_exit_codes)
        observed_exit_codes_set = set(observed_exit_codes)

        unexpected_exit_codes = observed_exit_codes_set - expected_exit_codes
        missing_exit_codes = expected_exit_codes - observed_exit_codes_set

        for unexpected_code in sorted(unexpected_exit_codes):
            self.errors.append(f"Unexpected exit code {unexpected_code}")

        for missing_code in sorted(missing_exit_codes):
            self.errors.append(f"Missing expected exit code {missing_code}")

        if unexpected_exit_codes or missing_exit_codes:
            expected_codes = ", ".join(str(e) for e in expect_exit_codes)
            self.errors.append(f"Expected exit code(s): {expected_codes}")
            self._set_status(status or TestStatus.FAILED)


class LogAnalyzer:
    """
    This class is used to analyze log_data parsed by the LogParser.
    """

    def __init__(self, test_spec: TestSpec, config: list[AnalyzeConfigEntry]):
        self.test_spec = test_spec
        self.config = config

    def analyze(
        self,
        log_data: dict[str, list[str]],
        ir_watchdog_status: X86InterruptWatchdog.Status,
    ) -> TestResult:
        """Analyze `log_data` using the analyze configuration."""
        result = TestResult(TestStatus.SUCCESS)
        if self.test_spec.disabled:
            result.status = TestStatus.DISABLED
            return result

        if ir_watchdog_status == X86InterruptWatchdog.Status.STOPPED:
            result.add_errors(
                ["Test killed, because no more interrupts were coming"],
                status=TestStatus.FAILED,
            )

        if (
            ir_watchdog_status == X86InterruptWatchdog.Status.TIMEOUT
            and not self.test_spec.expect_timeout
        ):
            result.add_errors(["Test execution timeout"], status=TestStatus.TIMEOUT)

        validate_exit_codes = ir_watchdog_status == X86InterruptWatchdog.Status.OK

        for entry_name, logs in log_data.items():
            config_entry = self._get_config_entry_by_name(entry_name)
            status = (
                None
                if not config_entry.set_status
                else TestStatus[config_entry.set_status]
            )
            if status is not None and status not in (
                TestStatus.PANIC,
                TestStatus.FAILED,
                TestStatus.TIMEOUT,
            ):
                status = TestStatus.FAILED

            if config_entry.mode == "add_as_error":
                result.add_errors(logs, status)

            elif config_entry.mode == "add_as_error_join":
                result.add_errors([f"```\n{''.join(logs)}```\n"], status)

            elif config_entry.mode == "add_as_error_last":
                result.add_errors(logs[0:1], status)

            elif config_entry.mode == "retry":
                if logs:
                    result.add_errors([f"Retry caused by {config_entry.name}"])
                    result.retry = True

            elif config_entry.mode == "expect_stdout":
                result.check_expect_stdout(logs, status)

            elif config_entry.mode == "exit_codes":
                if validate_exit_codes:
                    result.check_exit_codes(
                        logs, self.test_spec.expect_exit_codes or [0], status
                    )

        return result

    def _get_config_entry_by_name(self, name: str) -> AnalyzeConfigEntry:
        return next((entry for entry in self.config if entry.name == name))
