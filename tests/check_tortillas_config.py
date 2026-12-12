import re
from pathlib import Path

import pytest

from tortillas.tortillas_config import TortillasConfig

BASE_CONFIG = Path("./tortillas_config.yml").read_text()


def _config_with_threads(tmp_path: Path, value: str) -> Path:
    config_path = tmp_path / "tortillas_config.yml"
    config_path.write_text(
        re.sub(r"(?m)^threads:.*$", f"threads: {value}", BASE_CONFIG)
    )
    return config_path


def test_parse_base_config() -> None:
    config = TortillasConfig(Path("./tortillas_config.yml"))

    assert config


@pytest.mark.parametrize("value", ["0", "8"])
def test_parse_threads_values(tmp_path: Path, value: str) -> None:
    config = TortillasConfig(_config_with_threads(tmp_path, value))

    assert config.threads == int(value)


@pytest.mark.parametrize("value", ["-1", "-2", "1.5", "true", '"auto"'])
def test_reject_invalid_threads_values(tmp_path: Path, value: str) -> None:
    with pytest.raises(SystemExit):
        TortillasConfig(_config_with_threads(tmp_path, value))
