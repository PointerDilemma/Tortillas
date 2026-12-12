"""This module handles tortillas configuration."""

from __future__ import annotations

import dataclasses
import re
import sys
from logging import Logger
from pathlib import Path

import yaml

from .utils import get_logger


@dataclasses.dataclass
class AnalyzeConfigEntry:
    """
    Configuration entry, that specifies how a certain type of log message
    should get parsed and interpreted.
    """

    name: str
    scope: str
    pattern: str
    mode: str

    set_status: str = dataclasses.field(default_factory=str)

    compiled_pattern: re.Pattern[str] | None = None

    def __post_init__(self) -> None:
        """Use `re.compile`, to compile the `self.pattern`."""
        self.compiled_pattern = re.compile(self.pattern, re.DOTALL)

    def get_compiled_pattern(self) -> re.Pattern[str]:
        assert self.compiled_pattern
        return self.compiled_pattern


@dataclasses.dataclass(init=False, eq=False)
class TortillasConfig:
    """
    Tortillas configuration class.

    The Constructor will automatically open and
    parse the tortillas config file.

    To add an option, add a member to this class.
    If it has a default value, you make it optional.
    """

    threads: int

    bootup_timeout_secs: int
    default_test_timeout_secs: int

    sc_tortillas_bootup: int
    sc_tortillas_finished: int

    analyze: list[AnalyzeConfigEntry] = dataclasses.field(default_factory=list)

    def __init__(self, config_file_path: Path):
        logger = get_logger("Tortillas config", prefix=True)

        config = _load_tortillas_config(config_file_path, logger)

        # This is manually setting all the attributes, to be able to
        # handle optional fields and construct ConfigEntry objects
        for field in dataclasses.fields(self):
            if field.name not in config.keys():
                if field.default is not dataclasses.MISSING:
                    continue
                logger.error(f'Expected option "{field.name}"')
                sys.exit(1)

            elif field.name == "threads":
                threads = config[field.name]
                if (
                    not isinstance(threads, int)
                    or isinstance(threads, bool)
                    or threads < 0
                ):
                    logger.error(
                        'Expected option "threads" to be an integer >= 0 (0 = auto)'
                    )
                    sys.exit(1)
                self.threads = threads
            elif field.name == "analyze":
                analyze_entries = config.pop("analyze")
                if not isinstance(analyze_entries, list):
                    logger.error('Expected option "analyze" to be a list')
                    sys.exit(1)
                self.analyze = [
                    AnalyzeConfigEntry(
                        name=str(entry["name"]),
                        scope=str(entry["scope"]),
                        pattern=str(entry["pattern"]),
                        mode=str(entry["mode"]),
                        set_status=str(entry.get("set_status", "")),
                    )
                    for entry in analyze_entries
                    if isinstance(entry, dict)
                ]
            else:
                logger.debug(f"{field.name}: {config[field.name]}")
                setattr(self, field.name, config[field.name])


def _load_tortillas_config(config_file_path: Path, logger: Logger) -> dict[str, object]:
    with config_file_path.open("r") as yaml_config_file:
        config_raw = yaml_config_file.read()

        try:
            config = yaml.safe_load(config_raw)
        except yaml.YAMLError as exc:
            logger.error(exc)
            sys.exit(1)

    if not isinstance(config, dict):
        logger.error("Expected the config file to contain a mapping")
        sys.exit(1)

    return {str(key): value for key, value in config.items()}
