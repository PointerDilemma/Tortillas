"""This module provides a class to visually keep track of testing progress."""

from __future__ import annotations

import threading
from enum import Enum
from typing import TYPE_CHECKING

from .utils import get_logger

if TYPE_CHECKING:
    import enlighten


def _fixed_cursor_location(*_args: object, **_kwargs: object) -> tuple[int, int]:
    """
    Set cursor to the first column, without asking the terminal.
    Needs to be locked because its not thread safe.
    """
    return 0, 0


class ProgressBar:
    """
    A progress bar that keeps track of running, failing and
    successfully completed tests.

    Relies on the `enlighten` module.
    If it is not present, or `no_progress_bar` is specified,
    this class will act as a dummy.

    Terminal access locked because enlighten is not thread safe.
    """

    class Counter(Enum):
        """Counter types, which index the `ProgressBar.counters` dict."""

        RUNNING = 1
        SUCCESS = 2
        FAIL = 3

    def __init__(self, no_progress_bar: bool = False):
        self.no_bar = no_progress_bar
        self._lock = threading.RLock()
        self.progress_manager: enlighten.Manager
        self.justify_center: enlighten.Justify
        self.status_bar: enlighten.StatusBar
        self.counters: dict[ProgressBar.Counter, enlighten.Counter] = {}
        self._counts: dict[ProgressBar.Counter, int] = {
            counter: 0 for counter in ProgressBar.Counter
        }
        if no_progress_bar:
            return

        try:
            import enlighten

            manager = enlighten.get_manager(threaded=True)
            term = getattr(manager, "term", None)
            if term is not None:
                if not term.does_styling:
                    manager.stop()
                    self.no_bar = True
                    return
                term.get_location = _fixed_cursor_location

            self.progress_manager = manager
            self.justify_center = enlighten.Justify.CENTER
            self.create_main_status_bar()
        except ImportError:
            self.no_bar = True
            get_logger("default").info(
                "Missing 'enlighten', continuing without a progress bar\n"
            )
        except Exception as exc:
            self.no_bar = True
            get_logger("default").warning(
                "Progress bar disabled (%s: %s)",
                type(exc).__name__,
                exc,
                exc_info=True,
            )

    def __del__(self) -> None:
        manager = getattr(self, "progress_manager", None)
        lock = getattr(self, "_lock", None)
        if getattr(self, "no_bar", True) or manager is None or lock is None:
            return

        try:
            with lock:
                manager.stop()
        except Exception:
            pass

    def refresh(self) -> None:
        """This function will redraw counters and update the elapsed time."""
        if self.no_bar:
            return

        with self._lock:
            try:
                self.status_bar.refresh()
            except Exception as exc:
                self._disable(exc)

    def create_main_status_bar(self) -> None:
        """Initialize the main status bar."""
        if self.no_bar:
            return

        self.status_bar = self.progress_manager.status_bar(
            status_format="Tortillas{fill}{status}{fill}{elapsed}",
            color="bold_black_on_white",
            justify=self.justify_center,
            autorefresh=True,
            status="Gathering tests",
            min_delta=1,
        )

    def update_main_status(self, status: str) -> None:
        """Update the status bar with a new status, specified by `status`."""
        if self.no_bar:
            return

        with self._lock:
            try:
                self.status_bar.update(status=status, force=True)
            except Exception as exc:
                self._disable(exc)

    def create_counters(self, total: int) -> None:
        """
        Initialize counters. `total` should be the number of test runs, that
        will be executed.
        """
        if self.no_bar:
            return

        with self._lock:
            try:
                term = self.progress_manager.term
                bar_format = (
                    "{desc}{desc_pad} {count_00:d}/{total:d}|{bar}| "
                    + "R:"
                    + term.blue("{count_0:{len_total}d}")
                    + " "
                    + "S:"
                    + term.green("{count_1:{len_total}d}")
                    + " "
                    + "F:"
                    + term.red("{count_2:{len_total}d}")
                    + " "
                )

                counter = self.progress_manager.counter(
                    total=total,
                    bar_format=bar_format,
                    desc="Completed",
                    unit="tests",
                    color="blue",
                    count=0,
                    leave=False,
                    autorefresh=True,
                )

                self.counters[self.Counter.RUNNING] = counter
                self.counters[self.Counter.SUCCESS] = counter.add_subcounter("green")
                self.counters[self.Counter.FAIL] = counter.add_subcounter("red")

                self._counts = {counter_type: 0 for counter_type in self.Counter}
                counter.refresh()
            except Exception as exc:
                self.counters.clear()
                self._disable(exc)

    def update_counter(
        self,
        counter: ProgressBar.Counter,
        from_counter: ProgressBar.Counter | None = None,
        incr: int = 1,
    ) -> None:
        """
        Update a counter by `incr`. If `from_counter` is specified,
        `incr` will additionally be subtracted from `from_counter`.
        """
        if self.no_bar or not isinstance(counter, self.Counter):
            return

        with self._lock:
            if not self.counters:
                return

            if isinstance(from_counter, self.Counter):
                self._counts[from_counter] = max(0, self._counts[from_counter] - incr)
                self._counts[counter] = max(0, self._counts[counter] + incr)
            else:
                self._counts[counter] = max(0, self._counts[counter] + incr)

            try:
                running = self._counts[self.Counter.RUNNING]
                success = self._counts[self.Counter.SUCCESS]
                fail = self._counts[self.Counter.FAIL]

                self.counters[self.Counter.RUNNING].count = running + success + fail
                self.counters[self.Counter.SUCCESS].count = success
                self.counters[self.Counter.FAIL].count = fail
                self.counters[self.Counter.RUNNING].update(0)
            except Exception as exc:
                self._disable(exc)

    def _disable(self, exc: Exception) -> None:
        """Turn the progress bar off after an unexpected enlighten failure."""
        if self.no_bar:
            return

        self.no_bar = True
        get_logger("default").warning(
            "Progress bar disabled after error (%s: %s)",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
