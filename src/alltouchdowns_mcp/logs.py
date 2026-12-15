"""Logging: what this server writes down, and what it never does.

What is logged: one JSON line per tool call (which tool, whether the caller was signed in, how
it ended, how long it took), a count of requests refused by each rate limit, and one line when
a library or this server reports a problem. What is never logged: IP addresses, tokens, user
ids, or anything a caller typed. Arguments and headers are free text, and a log is a place
data tends to be forgotten in.

A problem line is where that rule is easiest to break, because its sentence is written by
someone else's code. The SDK reports a request for a prompt it does not have with the name it
was asked for, and an exception's message repeats the value it choked on. So neither the
sentence nor the text of a traceback is ever written. What is written comes from the code and
never from a request: which logger spoke and how loudly, the file and line it spoke from, and
for an exception its type and the lines it passed through.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import threading
import time
import traceback
import warnings
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any, TextIO

_REQUESTS = logging.getLogger("alltouchdowns.requests")
# The loggers of this package. Their sentences are written in this repository, and each one
# takes nothing from a request but a tool name already checked against the tools that exist.
_OWN = "alltouchdowns_mcp"

SECONDS_BETWEEN_REFUSAL_LINES = 60
SECONDS_BETWEEN_PROBLEM_LINES = 60
FRAMES_KEPT = 8  # of a traceback, counted from the line that raised
KINDS_REMEMBERED = 500


def configure() -> None:
    """Take over everything this process logs. Call it before the app is built."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    _REQUESTS.addHandler(handler)
    _REQUESTS.setLevel(logging.INFO)
    _REQUESTS.propagate = False

    # Every other record in the process ends at the root logger, whichever library wrote it,
    # so that is where the sentences are taken out. Whatever was listening there is removed:
    # the SDK hangs a handler on the root logger that prints records in full.
    problems = ProblemLines()
    root = logging.getLogger()
    for other in root.handlers[:]:
        root.removeHandler(other)
    root.addHandler(problems)
    root.setLevel(logging.WARNING)
    # A record that finds no handler at all is printed in full by a handler of last resort.
    # uvicorn leaves its access logger in that state.
    logging.lastResort = problems

    # Three ways out that are not logging. Python prints a warning itself, and it prints an
    # exception that ends a thread, or one raised where nothing can catch it (in a finaliser,
    # say), each with its text. An exception that ends the main thread is left alone: that is
    # the server failing to start, before any request, and its text is what explains it.
    warnings.showwarning = problems.python_warning

    def thread_ended(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not SystemExit:  # as Python itself treats it: not an error
            problems.uncaught("threading.excepthook", args.exc_value)

    def unraisable(args: sys.UnraisableHookArgs) -> None:
        problems.uncaught("sys.unraisablehook", args.exc_value)

    threading.excepthook = thread_ended
    sys.unraisablehook = unraisable

    # The SDK logs a refused Host or Origin header word for word, and a header is caller-written
    # text. Those requests are already answered with 421 or 403; there is nothing to act on,
    # so they get no line at all.
    logging.getLogger("mcp.server.transport_security").setLevel(logging.ERROR)


def record(event: str, **fields: Any) -> None:
    line = {"at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "event": event, **fields}
    _REQUESTS.info(json.dumps(line, separators=(",", ":")))


class RefusalCount:
    """Reports how many requests a rate limit has refused, in at most one line a minute.

    One line per refused request would let a flood of requests become a flood of log lines.
    Each line carries the number refused since the previous line.
    """

    def __init__(self, limit: str) -> None:
        self.limit = limit
        self._refused = 0
        self._last_line_at: float | None = None

    def add(self) -> None:
        self._refused += 1
        now = time.monotonic()
        due = (
            self._last_line_at is None or now - self._last_line_at >= SECONDS_BETWEEN_REFUSAL_LINES
        )
        if due:
            record("rate_limited", limit=self.limit, refused=self._refused)
            self._refused, self._last_line_at = 0, now


class ProblemLines(logging.Handler):
    """Writes each warning or error as one line with no free text in it (see `describe`).

    The same problem is written at most once a minute, for the reason `RefusalCount` gives: a
    caller who can cause a line can cause it thousands of times. A later line says under
    `times` how often the problem came up since the line before it. So the count of a burst is
    only written when the problem next comes up, and never if it does not.

    Nothing here raises: a log line is not worth failing a request for.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(logging.WARNING)
        self._clock = clock
        # For each kind of problem: how many are waiting to be reported, and when the last
        # line about it was written.
        self._kinds: dict[str, tuple[int, float]] = {}

    def emit(self, record: logging.LogRecord) -> None:
        # Never `handleError`, the usual way out of a failing handler: it prints the record
        # it could not handle, sentence and arguments included.
        try:
            fields = describe(record)
        except Exception as error:
            fields = {"logger": __name__, "level": "ERROR", "error": type(error).__name__}
        self.write(fields)

    def python_warning(
        self,
        message: Warning | str,
        category: type[Warning],
        filename: str,
        lineno: int,
        file: TextIO | None = None,
        line: str | None = None,
    ) -> None:
        """Stands in for `warnings.showwarning`: the kind of warning and where, not its text."""
        self.write(
            {
                "logger": "py.warnings",
                "level": "WARNING",
                "where": place(filename, lineno),
                "warning": category.__name__,
            }
        )

    def uncaught(self, source: str, error: BaseException | None) -> None:
        """An exception nothing caught, reported by the Python hook named in `source`."""
        fields: dict[str, Any] = {"logger": source, "level": "ERROR"}
        with contextlib.suppress(Exception):
            if error is not None:
                fields |= _error_fields(error)
        self.write(fields)

    def write(self, fields: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            times = self._due(json.dumps(fields, sort_keys=True))
            if times:
                record("problem", **fields, **({"times": times} if times > 1 else {}))

    def _due(self, kind: str) -> int:
        """Count one more problem of this kind. If a line is due, how many it stands for."""
        self.acquire()  # a warning can arrive from another thread than a log record
        try:
            now = self._clock()
            waiting, last_line_at = self._kinds.get(kind, (0, None))
            waiting += 1
            if last_line_at is not None and now - last_line_at < SECONDS_BETWEEN_PROBLEM_LINES:
                self._kinds[kind] = (waiting, last_line_at)
                return 0
            if len(self._kinds) >= KINDS_REMEMBERED:
                # Kinds come from lines of code, so there are few. This is a ceiling all the
                # same: everything is forgotten, and the counts held back are lost with it.
                self._kinds.clear()
            self._kinds[kind] = (0, now)
            return waiting
        finally:
            self.release()


def describe(logged: logging.LogRecord) -> dict[str, Any]:
    """The parts of a log record that no request can put words into.

    A logger's name, a level, a file, a line number and an exception's type are all fixed by
    the code. The sentence is not: it is kept only for this server's own loggers.
    """
    fields: dict[str, Any] = {
        "logger": logged.name,
        "level": logged.levelname,
        "where": place(logged.pathname, logged.lineno),
    }
    if logged.name == _OWN or logged.name.startswith(f"{_OWN}."):
        fields["message"] = logged.getMessage()
    error = logged.exc_info[1] if logged.exc_info else None
    if error is not None:
        fields |= _error_fields(error)
    elif isinstance(logged.msg, BaseException):
        # Some code logs the exception itself as the sentence. uvicorn does when it cannot
        # start, and then the type is most of what there is to know.
        fields["error"] = type(logged.msg).__name__
    return fields


def _error_fields(error: BaseException) -> dict[str, Any]:
    """An exception without its message: its type, the lines it passed through, and the type
    and line of whatever lay underneath it."""
    fields: dict[str, Any] = {"error": type(error).__name__}
    trace = _trace(error)
    if trace:
        fields["trace"] = trace
    cause = _first_cause(error)
    if cause is not None:
        fields["cause"] = type(cause).__name__
        fields["cause_where"] = (_trace(cause) or ["unknown"])[-1]
    return fields


def place(path: str, line: int | None) -> str:
    """A line of code, as `package/module.py:123`.

    The file is named as it is installed, from the package directory down, so the same line
    reads the same on every machine. Any other file is named by its directory and its name.
    """
    parts = PurePath(path).parts
    if "site-packages" in parts:
        parts = parts[len(parts) - parts[::-1].index("site-packages") :]
    else:
        parts = parts[-2:]
    return f"{'/'.join(parts)}:{line}"


def _trace(error: BaseException) -> list[str]:
    """The lines an exception passed through, the one that raised it last."""
    places = [
        place(frame.f_code.co_filename, line)
        for frame, line in traceback.walk_tb(error.__traceback__)
    ]
    return places[-FRAMES_KEPT:]


def _first_cause(error: BaseException) -> BaseException | None:
    """The exception underneath the one that was logged, if there is one.

    Libraries wrap errors in errors, and a task group reports a failure as a group. The type
    worth reading is the one at the bottom.
    """
    current = error
    for _ in range(20):  # a chain can loop
        below = current.__cause__
        if below is None and not current.__suppress_context__:
            below = current.__context__
        if below is None and isinstance(current, BaseExceptionGroup):
            below = current.exceptions[0]
        if below is None:
            break
        current = below
    return None if current is error else current
