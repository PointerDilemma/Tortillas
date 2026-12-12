"""This module provides some utility functions."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from typing import cast

from .constants import (
    AUTO_THREADS_CAP,
    AUTO_THREADS_FLOOR,
    AUTO_THREADS_PER_CPU,
    LOG_LEVEL,
)


def available_cpu_count() -> int:
    """
    Return the number of CPUs available to this process.
    """
    sched_getaffinity = cast(
        Callable[[int], set[int]] | None,
        getattr(os, "sched_getaffinity", None),
    )

    if callable(sched_getaffinity):
        try:
            return max(1, len(sched_getaffinity(0)))
        except Exception:
            pass

    try:
        return max(1, os.cpu_count() or 1)
    except Exception:
        return 1


def auto_thread_count(run_count: int) -> int:
    """
    Calculate the number of workers for auto thread mode.
    """
    if run_count <= 0:
        return 0

    cpu_limit = max(
        AUTO_THREADS_FLOOR,
        available_cpu_count() * AUTO_THREADS_PER_CPU,
    )

    return min(run_count, cpu_limit, AUTO_THREADS_CAP)


def get_logger(name: str, prefix: bool = False) -> logging.Logger:
    """
    Get a logger for `name`. If `prefix` is `True`, then each log string will
    be prefixed with `name`.
    """
    log = logging.getLogger(name)
    if not log.handlers:
        log.propagate = False
        console_handler = logging.StreamHandler()
        log.addHandler(console_handler)
        log_format = "%(name)s: %(message)s" if prefix else "%(message)s"
        console_handler.setFormatter(logging.Formatter(log_format))
    log.setLevel(LOG_LEVEL)
    return log


def escape_ansi(content: bytes) -> bytes:
    """
    This function strips all ansi escape sequences from `content`.

    I took the regex from this post: https://stackoverflow.com/a/14693789
    THis matches 7-bit C1 ANSI sequences but not 8-bit ones!!
    """
    ansi_re = re.compile(
        rb"""
        \x1B  # ESC
        (?:   # 7-bit C1 Fe (except CSI)
            [@-Z\\-_]
        |     # or [ for CSI, followed by a control sequence
            \[
            [0-?]*  # Parameter bytes
            [ -/]*  # Intermediate bytes
            [@-~]   # Final byte
        )
    """,
        re.VERBOSE,
    )
    return ansi_re.sub(b"", content)
