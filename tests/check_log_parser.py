import re
from pathlib import Path

from tortillas.log_parser import LogParser
from tortillas.tortillas_config import AnalyzeConfigEntry

LOG_FILE_PATH = Path("./tests/assets/out_log.txt")


def test_log_splitting() -> None:
    config_entry = AnalyzeConfigEntry(
        name="test", scope="SYSCALL", pattern=r"(.*)", mode=""
    )

    log_parser = LogParser(log_file_path=LOG_FILE_PATH, config=[config_entry])

    log_data = log_parser.parse()

    assert config_entry.name in log_data
    assert (
        "Syscall::EXIT: called, exit_code: 1237619379\n" in log_data[config_entry.name]
    )


def test_parsing_int_splitting() -> None:
    config_entry = AnalyzeConfigEntry(
        name="test", scope="SYSCALL", pattern=r"exit_code: (\d+)", mode=""
    )

    log_parser = LogParser(log_file_path=LOG_FILE_PATH, config=[config_entry])

    log_data = log_parser.parse()

    assert config_entry.name in log_data
    assert "1237619379" in log_data[config_entry.name]


def test_multiple_config_entries() -> None:
    config = [
        AnalyzeConfigEntry(name="a", scope="SYSCALL", pattern="(.*)", mode=""),
        AnalyzeConfigEntry(name="b", scope="THREAD", pattern="(kill: (.*))", mode=""),
        AnalyzeConfigEntry(
            name="c", scope="PAGEFAULT", pattern=r"(Address:\s+0x[0-9a-fA-F]+)", mode=""
        ),
    ]

    log_parser = LogParser(log_file_path=LOG_FILE_PATH, config=config)

    log_data = log_parser.parse()

    for entry in config:
        assert entry.name in log_data

    assert any("kill" in log for log in log_data["b"])
    assert "Address:          0x8006000" in log_data["c"]


def test_interleaved_scopes_on_one_line(tmp_path: Path) -> None:
    log_path = tmp_path / "out.log"
    log_path.write_text(
        "[THREAD     ][SYSCALL    ]Syscall::EXIT: called, exit_code: 0\n"
    )
    config_entry = AnalyzeConfigEntry(
        name="exit_codes",
        scope="SYSCALL",
        pattern=r"Syscall::EXIT: called, exit_code: (\d+)",
        mode="exit_codes",
    )

    parser = LogParser(log_file_path=log_path, config=[config_entry])

    assert parser.parse()[config_entry.name] == ["0"]


def test_end_marker_excludes_post_completion_output() -> None:
    config_entry = AnalyzeConfigEntry(
        name="test", scope="SYSCALL", pattern=r"(.*)", mode=""
    )
    end_marker = re.compile(
        rb"\[SYSCALL\s*\]\s*Syscall\s+42069\s+called with arguments"
    )

    log_parser = LogParser(
        log_file_path=LOG_FILE_PATH, config=[config_entry], end_marker=end_marker
    )

    logs = log_parser.parse()[config_entry.name]

    assert any("Syscall::EXIT: called, exit_code: 1237619379" in log for log in logs)
    assert not any("SWEB: />" in log for log in logs)
    assert not any("Syscall 4 called" in log for log in logs)
