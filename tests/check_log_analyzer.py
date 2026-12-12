from pathlib import Path

from tortillas.log_analyzer import LogAnalyzer, TestStatus
from tortillas.log_parser import LogParser
from tortillas.qemu_interface import X86InterruptWatchdog
from tortillas.test_specification import TestSpec
from tortillas.tortillas_config import AnalyzeConfigEntry

LOG_FILE_PATH = Path("./tests/assets/out_log.txt")
TEST_SPEC_PATH = Path("./tests/assets/test_spec.txt")


def _get_log_data(config_entry: AnalyzeConfigEntry) -> dict[str, list[str]]:
    log_parser = LogParser(log_file_path=LOG_FILE_PATH, config=[config_entry])

    return log_parser.parse()


def _get_test_spec() -> TestSpec:
    return TestSpec("pytest", TEST_SPEC_PATH)


def test_analyze_add_as_error() -> None:
    config_entry = AnalyzeConfigEntry(
        name="test",
        scope="SYSCALL",
        pattern=r"(.*)",
        mode="add_as_error",
        set_status="PANIC",
    )

    log_data = _get_log_data(config_entry)

    analyzer = LogAnalyzer(test_spec=_get_test_spec(), config=[config_entry])

    result = analyzer.analyze(log_data, X86InterruptWatchdog.Status.OK)

    assert result.errors
    assert result.status == TestStatus.PANIC


def test_analyze_exit_codes() -> None:
    log_data = {"test": ["1", "2", "3", "4"]}

    config_entry = AnalyzeConfigEntry(
        name="test", scope="", pattern="", mode="exit_codes", set_status="FAILED"
    )

    analyzer = LogAnalyzer(test_spec=_get_test_spec(), config=[config_entry])

    result = analyzer.analyze(log_data, X86InterruptWatchdog.Status.OK)

    assert result.errors == [
        "Unexpected exit code 1",
        "Unexpected exit code 2",
        "Unexpected exit code 3",
        "Unexpected exit code 4",
        "Missing expected exit code 1237619379",
        "Expected exit code(s): 1237619379",
    ]

    assert result.status == TestStatus.FAILED


def test_expect_stdout() -> None:
    log_data = {"test": ["TORTILLAS EXPECT: A", "A", "TORTILLAS EXPECT: B"]}

    config_entry = AnalyzeConfigEntry(
        name="test", scope="", pattern="", mode="expect_stdout", set_status="FAILED"
    )

    analyzer = LogAnalyzer(test_spec=_get_test_spec(), config=[config_entry])

    result = analyzer.analyze(log_data, X86InterruptWatchdog.Status.OK)

    # test_result.errors:
    # 1x Expected output: B
    # 1x Actual output: A
    assert len(result.errors) == 2

    assert result.status == TestStatus.FAILED


def test_stopped_guest_fails() -> None:
    analyzer = LogAnalyzer(test_spec=_get_test_spec(), config=[])

    result = analyzer.analyze({}, X86InterruptWatchdog.Status.STOPPED)

    assert result.status == TestStatus.FAILED
    assert any("no more interrupts" in error for error in result.errors)


def test_stopped_guest_fails_even_if_timeout_is_expected() -> None:
    spec = _get_test_spec()
    spec.expect_timeout = True
    analyzer = LogAnalyzer(test_spec=spec, config=[])

    result = analyzer.analyze({}, X86InterruptWatchdog.Status.STOPPED)

    assert result.status == TestStatus.FAILED


def test_expected_timeout_passes() -> None:
    spec = _get_test_spec()
    spec.expect_timeout = True
    analyzer = LogAnalyzer(test_spec=spec, config=[])

    result = analyzer.analyze({}, X86InterruptWatchdog.Status.TIMEOUT)

    assert result.status == TestStatus.SUCCESS


def test_panic_status_overrides_stopped_guest() -> None:
    config_entry = AnalyzeConfigEntry(
        name="panic",
        scope="KERNEL PANIC",
        pattern="(.*)",
        mode="add_as_error",
        set_status="PANIC",
    )
    analyzer = LogAnalyzer(test_spec=_get_test_spec(), config=[config_entry])

    result = analyzer.analyze(
        {"panic": ["Assertion false failed"]}, X86InterruptWatchdog.Status.STOPPED
    )

    assert result.status == TestStatus.PANIC
