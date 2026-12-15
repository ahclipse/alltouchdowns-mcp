"""Problem lines: what a warning or an error from any logger is reduced to before it is written."""

from __future__ import annotations

import json
import logging
import traceback
import warnings
from collections.abc import Callable, Iterator

import pytest

from alltouchdowns_mcp import logs

SECRET = "Chiefs-hunter2"  # stands for anything a caller typed


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def handler(clock: Clock) -> logs.ProblemLines:
    return logs.ProblemLines(clock)


@pytest.fixture
def logger_named(handler: logs.ProblemLines) -> Iterator[Callable[[str], logging.Logger]]:
    """A logger of the given name whose records reach the problem-line handler and nothing else."""
    made: list[logging.Logger] = []

    def make(name: str) -> logging.Logger:
        logger = logging.getLogger(name)
        logger.addHandler(handler)
        logger.propagate = False
        made.append(logger)
        return logger

    yield make
    for logger in made:
        logger.removeHandler(handler)
        logger.propagate = True


@pytest.fixture
def written(caplog: pytest.LogCaptureFixture) -> Callable[[], list[dict]]:
    """The lines written so far."""
    caplog.set_level("INFO", logger="alltouchdowns.requests")

    def lines() -> list[dict]:
        return [
            json.loads(record.getMessage())
            for record in caplog.records
            if record.name == "alltouchdowns.requests"
        ]

    return lines


def ask_for_a_prompt_that_does_not_exist(name: str) -> None:
    """Fails the way the SDK does: a ValueError that repeats the name, raised from another."""
    try:
        raise ValueError(f"Unknown prompt: {name}")
    except ValueError as error:
        raise ValueError(str(error)) from error


def test_a_library_error_is_written_without_its_sentence_or_the_exception_text(
    logger_named, written
) -> None:
    """The case found in production: a traceback ending in `Unknown prompt: <the name sent>`."""
    library = logger_named("somelibrary.server.runner")

    try:
        ask_for_a_prompt_that_does_not_exist(SECRET)
    except ValueError:
        library.exception("handler for %r raised", SECRET)

    [line] = written()
    assert "hunter2" not in json.dumps(line) and "hiefs" not in json.dumps(line)
    assert set(line) == {
        "at", "event", "logger", "level", "where", "error", "trace", "cause", "cause_where",
    }  # fmt: skip
    assert (line["event"], line["logger"], line["level"]) == (
        "problem",
        "somelibrary.server.runner",
        "ERROR",
    )
    assert (line["error"], line["cause"]) == ("ValueError", "ValueError")
    # Every place is a file and a line of code, and here all of them are in this file.
    places = [line["where"], line["cause_where"], *line["trace"]]
    assert len(line["trace"]) == 2
    assert all(place.rpartition(":")[0] == "tests/test_logs.py" for place in places)
    assert all(place.rpartition(":")[2].isdigit() for place in places)


def test_a_library_warning_is_written_without_its_sentence(logger_named, written) -> None:
    library = logger_named("somelibrary.transport")

    library.warning("Invalid Host header: %s", SECRET)
    library.error(f"dropped {SECRET!r}: malformed params")

    first, second = written()
    assert SECRET not in json.dumps([first, second])
    assert set(first) == set(second) == {"at", "event", "logger", "level", "where"}
    assert (first["level"], second["level"]) == ("WARNING", "ERROR")
    assert first["where"] != second["where"]


def test_this_servers_own_sentences_are_written_as_they_are(logger_named, written) -> None:
    """They are written in this repository and take nothing from a request."""
    own = logger_named("alltouchdowns_mcp.guard")
    lookalike = logger_named("alltouchdowns_mcp_but_not_ours")

    own.error("tool result withheld (%s): it contained a banned term", "get_player")
    lookalike.error("said by %s", SECRET)

    ours, theirs = written()
    assert ours["message"] == "tool result withheld (get_player): it contained a banned term"
    assert "message" not in theirs and SECRET not in json.dumps(theirs)


def test_the_same_problem_is_written_at_most_once_a_minute_with_a_count(
    logger_named, written, clock: Clock
) -> None:
    """Otherwise one caller repeating one bad request could fill the log."""
    library = logger_named("somelibrary.server.runner")

    def report() -> None:
        library.error("handler for %r raised", SECRET)

    for _ in range(5):
        report()
    clock.now += logs.SECONDS_BETWEEN_PROBLEM_LINES - 1
    report()
    assert len(written()) == 1 and "times" not in written()[0]

    clock.now += 1
    report()

    first, second = written()
    assert second["times"] == 6  # the five held back, and this one
    assert {**second, "at": first["at"]} == {**first, "times": 6}


def test_a_different_problem_is_not_held_back_by_the_first(logger_named, written) -> None:
    library = logger_named("somelibrary.server.runner")

    for error in (ValueError(SECRET), KeyError(SECRET), ValueError(SECRET)):
        try:
            raise error
        except Exception:
            library.exception("handler raised")

    assert [line["error"] for line in written()] == ["ValueError", "KeyError"]


def test_a_long_traceback_keeps_only_the_frames_nearest_the_error(logger_named, written) -> None:
    library = logger_named("somelibrary.server.runner")

    def descend(depth: int) -> None:
        if depth == 0:
            raise RuntimeError(SECRET)
        descend(depth - 1)

    frames = []
    try:
        descend(40)
    except RuntimeError as error:
        library.exception("handler raised")
        frames = list(traceback.walk_tb(error.__traceback__))

    [line] = written()
    assert len(frames) == 42 and len(line["trace"]) == logs.FRAMES_KEPT
    # The last one is the `raise` itself, and the one before it a different line: the call.
    assert line["trace"][-1] == f"tests/test_logs.py:{frames[-1][1]}"
    assert line["trace"][-2] == f"tests/test_logs.py:{frames[-2][1]}" != line["trace"][-1]
    assert "cause" not in line and "cause_where" not in line


def test_a_group_of_errors_names_the_first_one_inside_it(logger_named, written) -> None:
    """Task groups report failures as a group, and the group's own type says nothing."""
    library = logger_named("somelibrary.server.runner")

    try:
        try:
            raise KeyError(SECRET)
        except KeyError as inner:
            raise ExceptionGroup(SECRET, [inner]) from None
    except ExceptionGroup:
        library.exception("session crashed")

    [line] = written()
    assert (line["error"], line["cause"]) == ("ExceptionGroup", "KeyError")
    assert SECRET not in json.dumps(line)


def test_a_python_warning_is_written_as_its_kind_and_place_only(
    handler: logs.ProblemLines, written
) -> None:
    """A warning's text can quote a value too: pydantic's names the value that did not fit."""
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        warnings.showwarning = handler.python_warning
        warnings.warn(f"Expected `int` but got `str` with value `'{SECRET}'`", UserWarning)  # noqa: B028

    [line] = written()
    assert SECRET not in json.dumps(line)
    assert set(line) == {"at", "event", "logger", "level", "where", "warning"}
    assert (line["logger"], line["level"], line["warning"]) == (
        "py.warnings",
        "WARNING",
        "UserWarning",
    )
    assert line["where"].rpartition(":")[0] == "tests/test_logs.py"


def test_an_exception_logged_as_the_sentence_is_written_as_its_type(logger_named, written) -> None:
    """uvicorn reports a port it cannot open this way, and that is all it says."""
    library = logger_named("somelibrary.server")

    library.error(OSError(48, f"address {SECRET} already in use"))

    [line] = written()
    assert SECRET not in json.dumps(line)
    assert set(line) == {"at", "event", "logger", "level", "where", "error"}
    assert line["error"] == "OSError"


def test_an_exception_that_nothing_caught_is_written_without_its_text(
    handler: logs.ProblemLines, written
) -> None:
    """Python prints these itself, message and all, unless something stands in for it."""
    try:
        ask_for_a_prompt_that_does_not_exist(SECRET)
    except ValueError as error:
        handler.uncaught("threading.excepthook", error)
    handler.uncaught("sys.unraisablehook", None)

    first, second = written()
    assert SECRET not in json.dumps([first, second])
    assert set(first) == {
        "at", "event", "logger", "level", "error", "trace", "cause", "cause_where",
    }  # fmt: skip
    assert (first["logger"], first["error"], first["cause"]) == (
        "threading.excepthook",
        "ValueError",
        "ValueError",
    )
    assert set(second) == {"at", "event", "logger", "level"}


def test_when_too_many_kinds_are_remembered_all_are_forgotten(
    handler: logs.ProblemLines, written
) -> None:
    """Kinds come from lines of code, so this ceiling should never be met. If it is, memory
    stays bounded and the price is a line written sooner than a minute after the last."""
    for number in range(logs.KINDS_REMEMBERED):
        handler.write({"logger": f"somelibrary.module{number}", "level": "ERROR"})
    handler.write({"logger": "somelibrary.module0", "level": "ERROR"})
    assert len(written()) == logs.KINDS_REMEMBERED  # the repeat was held back

    handler.write({"logger": "somelibrary.one.more", "level": "ERROR"})  # over the ceiling
    handler.write({"logger": "somelibrary.module0", "level": "ERROR"})

    assert [line["logger"] for line in written()[logs.KINDS_REMEMBERED :]] == [
        "somelibrary.one.more",
        "somelibrary.module0",
    ]
    assert "times" not in written()[-1]  # the count held back for it went with the rest


def test_a_line_that_cannot_be_written_fails_nothing(
    handler: logs.ProblemLines, logger_named, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A warning is raised into the code that warned if the function showing it raises."""
    library = logger_named("somelibrary.server.runner")

    def fail(event: str, **fields: object) -> None:
        raise OSError(SECRET)

    monkeypatch.setattr(logs, "record", fail)

    library.error("handler for %r raised", SECRET)
    handler.python_warning(SECRET, UserWarning, "somelibrary/module.py", 7)
    handler.uncaught("threading.excepthook", ValueError(SECRET))


def test_a_record_that_cannot_be_described_is_still_never_written_raw(
    logger_named, written, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The standard handler reports its own failures by printing the record, text and all."""
    library = logger_named("somelibrary.server.runner")

    def fail(record: logging.LogRecord) -> dict:
        raise TypeError(SECRET)

    monkeypatch.setattr(logs, "describe", fail)

    library.error("handler for %r raised", SECRET)

    [line] = written()
    assert line["event"] == "problem" and line["logger"] == "alltouchdowns_mcp.logs"
    assert line["error"] == "TypeError"
    captured = capsys.readouterr()
    assert SECRET not in json.dumps(line) + captured.out + captured.err


@pytest.mark.parametrize(
    ("path", "place"),
    [
        ("/app/.venv/lib/python3.12/site-packages/mcp/server/runner.py", "mcp/server/runner.py:7"),
        ("/app/.venv/lib/python3.12/site-packages/alltouchdowns_mcp/guard.py",
         "alltouchdowns_mcp/guard.py:7"),
        ("/usr/local/lib/python3.12/asyncio/base_events.py", "asyncio/base_events.py:7"),
        ("runner.py", "runner.py:7"),
    ],
)  # fmt: skip
def test_a_place_is_the_file_as_installed_and_the_line(path: str, place: str) -> None:
    assert logs.place(path, 7) == place
