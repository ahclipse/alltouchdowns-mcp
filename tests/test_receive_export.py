"""The receive script on the server host: what it publishes, and everything it refuses.

The script is run as a process of its own with the file on standard input, the way sshd runs
it for the push key. A few tests further down need one of its limits turned down so that they
do not take minutes, or look at how it opens a file; they say how they do it.
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import IO, NamedTuple

import pytest

from alltouchdowns_mcp.db import open_database
from tests.conftest import FIXTURE_DB

SCRIPT = Path(__file__).parents[1] / "deploy" / "server" / "receive_export.py"
# The Python that runs the script. On the server host that is the system's own, with the
# system's own SQLite, so CI runs this file a second time with RECEIVE_EXPORT_PYTHON pointing
# at /usr/bin/python3.
PYTHON = os.environ.get("RECEIVE_EXPORT_PYTHON", sys.executable)
COMMAND = [PYTHON, "-I", str(SCRIPT)]  # -I as on the script's first line

FIXTURE = FIXTURE_DB.read_bytes()
FIXTURE_AT = "2026-11-16T21:47:24Z"  # the fixture's exported_at
LATER = "2026-11-17T08:00:00Z"
PUBLISHED_FIXTURE = (
    f"published exported_at={FIXTURE_AT} data_through=2020-02-02"
    " games=534 touchdowns=2695 players=819 bytes=872448"
)
PAGE = 4096

# Exactly one line, in plain characters, with the prefix and a UTC time.
ONE_LINE = re.compile(r"\[receive-export \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\] ([ -~]+)\n")


class Outcome(NamedTuple):
    code: int
    message: str  # the line it printed, without the prefix


def one_line(code: int, stdout: bytes, stderr: bytes) -> Outcome:
    """Every run, whatever happened, prints one line and nothing else. No traceback, ever."""
    assert stderr == b""
    line = ONE_LINE.fullmatch(stdout.decode())
    assert line, stdout
    return Outcome(code, line[1])


def run(
    arguments: list[str],
    upload: bytes | IO[bytes],
    *,
    env: dict[str, str] | None = None,
    umask: int = -1,
) -> Outcome:
    """Run the script with these arguments and `upload` on its standard input."""
    done = subprocess.run(
        [*COMMAND, *arguments],
        input=upload if isinstance(upload, bytes) else None,
        stdin=None if isinstance(upload, bytes) else upload,
        capture_output=True,
        timeout=60,
        env=env,
        umask=umask,
        check=False,
    )
    return one_line(done.returncode, done.stdout, done.stderr)


def push(
    data_dir: Path,
    upload: bytes | IO[bytes],
    *options: str,
    env: dict[str, str] | None = None,
    umask: int = -1,
) -> Outcome:
    return run([*options, str(data_dir)], upload, env=env, umask=umask)


def snapshot(data_dir: Path) -> dict[str, bytes]:
    """Every file in the directory and what it holds, apart from the empty lock file."""
    return {
        path.name: path.read_bytes() for path in data_dir.iterdir() if path.name != ".receive.lock"
    }


def refused(data_dir: Path, upload: bytes, *options: str, env: dict[str, str] | None = None) -> str:
    """Push something that must be refused. Checks that mcp.db is byte for byte what it was and
    that no temporary file is left, then returns the reason given."""
    before = snapshot(data_dir)
    outcome = push(data_dir, upload, *options, env=env)
    assert outcome.code == 3, outcome
    assert outcome.message.startswith("REFUSED: ")
    assert snapshot(data_dir) == before
    return outcome.message


def variant(tmp_path: Path, *changes: str, exported_at: str = LATER) -> bytes:
    """The bytes of a copy of the fixture with `changes` applied. Unless told otherwise it is
    dated a few hours after the fixture, so it counts as the newer file."""
    path = tmp_path / "variant.db"
    shutil.copyfile(FIXTURE_DB, path)
    db = sqlite3.connect(path)
    try:
        db.execute("UPDATE meta SET value = ? WHERE key = 'exported_at'", (exported_at,))
        for change in changes:
            db.execute(change)
        db.commit()
    finally:
        db.close()
    return path.read_bytes()


def ahead(**by: int) -> str:
    return (datetime.now(UTC) + timedelta(**by)).strftime("%Y-%m-%dT%H:%M:%SZ")


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    directory.mkdir()
    return directory


@pytest.fixture
def serving(data_dir: Path) -> Path:
    """A data directory where the fixture is already being served."""
    (data_dir / "mcp.db").write_bytes(FIXTURE)
    return data_dir


# --- Publishing -------------------------------------------------------------------------------


def test_first_upload_is_published(data_dir: Path) -> None:
    outcome = push(data_dir, FIXTURE)

    assert outcome == Outcome(0, PUBLISHED_FIXTURE)
    assert snapshot(data_dir) == {"mcp.db": FIXTURE}
    assert mode(data_dir / "mcp.db") == 0o644


def test_published_file_is_readable_by_the_server_whatever_the_umask(data_dir: Path) -> None:
    assert push(data_dir, FIXTURE, umask=0o077).code == 0

    assert mode(data_dir / "mcp.db") == 0o644


def test_newer_upload_replaces_the_served_file_and_keeps_the_old_one(
    serving: Path, tmp_path: Path
) -> None:
    old_file = (serving / "mcp.db").stat().st_ino
    newer = variant(tmp_path)

    outcome = push(serving, newer)

    assert outcome.code == 0
    assert outcome.message == PUBLISHED_FIXTURE.replace(FIXTURE_AT, LATER)
    assert snapshot(serving) == {"mcp.db": newer, "mcp.db.prev": FIXTURE}
    # The old file itself under a second name, not a copy of it.
    assert (serving / "mcp.db.prev").stat().st_ino == old_file

    newest = variant(tmp_path, exported_at="2026-11-18T08:00:00Z")
    assert push(serving, newest).code == 0
    assert snapshot(serving) == {"mcp.db": newest, "mcp.db.prev": newer}


def test_same_bytes_again_are_reported_unchanged_and_nothing_is_touched(serving: Path) -> None:
    before = (serving / "mcp.db").stat()

    outcome = push(serving, FIXTURE)

    assert outcome == Outcome(0, f"unchanged exported_at={FIXTURE_AT}")
    assert snapshot(serving) == {"mcp.db": FIXTURE}  # and no mcp.db.prev
    after = (serving / "mcp.db").stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_file_dated_two_minutes_ahead_is_accepted(serving: Path, tmp_path: Path) -> None:
    """Two clocks never agree exactly, so a little way into the future is allowed."""
    assert push(serving, variant(tmp_path, exported_at=ahead(minutes=2))).code == 0


def test_reader_with_the_old_file_open_keeps_reading_it(data_dir: Path, tmp_path: Path) -> None:
    assert push(data_dir, FIXTURE).code == 0
    served = data_dir / "mcp.db"
    newer = variant(tmp_path, "DELETE FROM touchdowns WHERE season = 2019 AND week = 21")

    def touchdowns(conn: sqlite3.Connection) -> int:
        return conn.execute("SELECT COUNT(*) FROM touchdowns").fetchone()[0]

    # Opened the way the server opens it for a tool call.
    with open_database(served, step_limit=20_000_000) as during:
        assert push(data_dir, newer).code == 0
        # The connection had not read the touchdowns yet. They still come from the old file.
        assert touchdowns(during.conn) == 2695
        assert dict(during.conn.execute("SELECT key, value FROM meta"))["exported_at"] == FIXTURE_AT

    with open_database(served, step_limit=20_000_000) as after:
        assert after.coverage.exported_at == LATER
        assert touchdowns(after.conn) < 2695


def test_run_that_died_between_the_two_renames_does_not_block_the_next(
    serving: Path, tmp_path: Path
) -> None:
    """Such a run leaves mcp.db.prev as a second name for the file still being served."""
    os.link(serving / "mcp.db", serving / "mcp.db.prev")
    newer = variant(tmp_path)

    assert push(serving, newer).code == 0

    assert snapshot(serving) == {"mcp.db": newer, "mcp.db.prev": FIXTURE}


# --- Uploads that are refused on their own account -------------------------------------------


def swap(at: int, replacement: bytes) -> bytes:
    return FIXTURE[:at] + replacement + FIXTURE[at + len(replacement) :]


def one_changed_bit(_: Path) -> bytes:
    """A flipped bit in a player's id, in one of the places it is stored. Every page is still
    well formed, so only comparing the tables with their indexes can notice."""
    at = FIXTURE.index(b"randy-moss")
    return swap(at, bytes([FIXTURE[at] ^ 1]))


def name_with_a_line_break(tmp_path: Path) -> bytes:
    """A broken table definition whose name tries to add a second line to the log."""
    return variant(
        tmp_path,
        'CREATE TABLE "extra\n[receive-export 2026-01-01T00:00:00Z] published" (x)',
        "PRAGMA writable_schema = ON",
        "UPDATE sqlite_master SET sql = 'not a definition' WHERE name LIKE 'extra%'",
    )


def with_index_on(tmp_path: Path, expression: str, rows: int) -> bytes:
    """A healthy-looking file with one more table, and an index on `expression` of its column
    n. The integrity check works the expression out for every row, even in a file opened
    read-only, so this is how a file can give the script work to do."""
    numbers = f"SELECT 1 UNION ALL SELECT n + 1 FROM numbers WHERE n < {rows}"
    definition = f"CREATE INDEX costly ON extra ({expression})".replace("'", "''")
    return variant(
        tmp_path,
        "CREATE TABLE extra (n INTEGER)",
        f"WITH RECURSIVE numbers (n) AS ({numbers}) INSERT INTO extra SELECT n FROM numbers",
        # Built on something cheap and then redefined, so that making the file is quick.
        "CREATE INDEX costly ON extra (n + 1)",
        "PRAGMA writable_schema = ON",
        f"UPDATE sqlite_master SET sql = '{definition}' WHERE name = 'costly'",
    )


def meta_without(key: str) -> Callable[[Path], bytes]:
    return lambda tmp_path: variant(tmp_path, f"DELETE FROM meta WHERE key = '{key}'")


def meta_set(key: str, value: str) -> Callable[[Path], bytes]:
    return lambda tmp_path: variant(
        tmp_path, f"UPDATE meta SET value = '{value}' WHERE key = '{key}'"
    )


def as_a_view(table: str) -> Callable[[Path], bytes]:
    return lambda tmp_path: variant(
        tmp_path,
        f"ALTER TABLE {table} RENAME TO real_{table}",
        f"CREATE VIEW {table} AS SELECT * FROM real_{table}",
    )


def meta_with_rows(tmp_path: Path, rows: int) -> bytes:
    """The fixture's meta table has 8 rows. This pads it out to `rows`."""
    more = f"SELECT 1 UNION ALL SELECT i + 1 FROM more WHERE i < {rows - 8}"
    return variant(
        tmp_path,
        f"WITH RECURSIVE more (i) AS ({more}) INSERT INTO meta SELECT 'extra' || i, 'x' FROM more",
    )


def emptied(table: str) -> Callable[[Path], bytes]:
    return lambda tmp_path: variant(tmp_path, f"DELETE FROM {table}")


# What is sent, and a part of the reason that must come back.
BAD_UPLOADS: dict[str, tuple[Callable[[Path], bytes], str]] = {
    "nothing at all": (lambda _: b"", "the upload was empty"),
    "random bytes": (lambda _: random.Random(7).randbytes(50_000), "not a SQLite database"),
    "a real header, then noise": (
        lambda _: swap(100, random.Random(7).randbytes(len(FIXTURE) - 100)),
        "cannot be read as a database",
    ),
    "cut in half": (lambda _: FIXTURE[: len(FIXTURE) // 2], "was it cut short?"),
    "cut at the end of a page": (lambda _: FIXTURE[: 100 * PAGE], "was it cut short?"),
    # SQLite on its own accepts this one: it reads the missing byte as a zero.
    "missing only its last byte": (lambda _: FIXTURE[:-1], "was it cut short?"),
    "one byte too long": (lambda _: FIXTURE + b"\x00", "its header describes 872448"),
    "a page overwritten": (
        lambda _: swap(100 * PAGE, b"\xff" * PAGE),
        "cannot be read as a database",
    ),
    "one changed bit": (one_changed_bit, "fails SQLite's integrity check"),
    "no meta table": (lambda t: variant(t, "DROP TABLE meta"), "no table named meta"),
    "no teams table": (lambda t: variant(t, "DROP TABLE teams"), "no table named teams"),
    "meta is a view": (
        as_a_view("meta"),
        "no table named meta (a view or a virtual table does not count)",
    ),
    "games is a view": (
        as_a_view("games"),
        "no table named games (a view or a virtual table does not count)",
    ),
    "a view beside the tables": (
        lambda t: variant(t, "CREATE VIEW extra AS SELECT 1"),
        "holds a view, a trigger or a virtual table",
    ),
    "a trigger": (
        lambda t: variant(t, "CREATE TRIGGER extra AFTER INSERT ON meta BEGIN SELECT 1; END"),
        "holds a view, a trigger or a virtual table",
    ),
    # The server reads meta whole on every call and every health check.
    "meta with too many rows": (lambda t: meta_with_rows(t, 101), "too many rows in meta (101)"),
    "meta has other columns": (
        lambda t: variant(t, "ALTER TABLE meta RENAME COLUMN value TO setting"),
        "cannot be read as a database: no such column: value",
    ),
    "no schema_version": (meta_without("schema_version"), "no text value for schema_version"),
    "no exported_at": (meta_without("exported_at"), "no text value for exported_at"),
    "no data_through": (meta_without("data_through"), "no text value for data_through"),
    "schema_version is a number": (
        lambda t: variant(
            t,
            "ALTER TABLE meta RENAME TO strict_meta",
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value)",
            "INSERT INTO meta SELECT key, value FROM strict_meta",
            "UPDATE meta SET value = 1 WHERE key = 'schema_version'",
        ),
        "no text value for schema_version",
    ),
    "exported_at is a date only": (meta_set("exported_at", "2026-11-17"), "is not a time like"),
    "exported_at is local time": (
        meta_set("exported_at", "2026-11-17T08:00:00+01:00"),
        "is not a time like",
    ),
    "no games": (emptied("games"), "no rows in games"),
    "no touchdowns": (emptied("touchdowns"), "no rows in touchdowns"),
    "no players": (emptied("players"), "no rows in players"),
    "no seasons": (emptied("seasons"), "no rows in seasons"),
    "no teams": (emptied("teams"), "no rows in teams"),
    "dated half an hour ahead": (
        lambda t: variant(t, exported_at=ahead(minutes=30)),
        "more than 10 minutes ahead of this host's clock",
    ),
    "dated tomorrow": (
        lambda t: variant(t, exported_at=ahead(days=1)),
        "more than 10 minutes ahead of this host's clock",
    ),
    "a name with a line break in it": (name_with_a_line_break, "malformed database schema"),
    # Eight megabytes, against a limit of one. Kept that small on purpose: if the limit ever
    # stopped working, this test would fail without taking gigabytes of memory to say so.
    "an index that builds a huge value": (
        lambda t: with_index_on(t, "length(hex(zeroblob(4000000 + n)))", rows=1),
        "cannot be read as a database: string or blob too big",
    ),
}


@pytest.mark.parametrize("what", BAD_UPLOADS)
def test_bad_upload_is_refused_and_the_served_file_is_untouched(
    what: str, serving: Path, tmp_path: Path
) -> None:
    build, reason = BAD_UPLOADS[what]

    assert reason in refused(serving, build(tmp_path))


def test_bad_upload_into_an_empty_directory_leaves_it_empty(data_dir: Path) -> None:
    refused(data_dir, FIXTURE[:-1])

    assert snapshot(data_dir) == {}


def test_text_from_the_file_cannot_add_to_the_report(serving: Path, tmp_path: Path) -> None:
    forged = "2020-02-02 games=1\n[receive-export 2026-01-01T00:00:00Z] published"
    upload = variant(tmp_path, f"UPDATE meta SET value = '{forged}' WHERE key = 'data_through'")

    outcome = push(serving, upload)  # which already insists on a single line

    assert re.fullmatch(
        rf"published exported_at={LATER} data_through=[0-9A-Za-z:._?-]+"
        r" games=534 touchdowns=2695 players=819 bytes=872448",
        outcome.message,
    )


# --- Uploads that are refused because of what is being served ----------------------------------


@pytest.mark.parametrize("stamp", ["2026-11-16T21:47:23Z", FIXTURE_AT], ids=["older", "same time"])
def test_upload_must_be_newer_than_the_served_file(
    stamp: str, serving: Path, tmp_path: Path
) -> None:
    upload = variant(
        tmp_path, "UPDATE meta SET value = '1' WHERE key = 'held_back'", exported_at=stamp
    )

    assert f"its exported_at {stamp} is not later than {FIXTURE_AT}" in refused(serving, upload)
    # Neither option is a way round it.
    refused(serving, upload, "--accept-shrink", "--accept-schema-change")


def test_schema_change_needs_a_person(serving: Path, tmp_path: Path) -> None:
    upload = variant(tmp_path, "UPDATE meta SET value = '2' WHERE key = 'schema_version'")

    assert "schema_version went from 1 to 2" in refused(serving, upload)
    assert "--accept-schema-change" in refused(serving, upload, "--accept-shrink")

    assert push(serving, upload, "--accept-schema-change").code == 0
    assert snapshot(serving) == {"mcp.db": upload, "mcp.db.prev": FIXTURE}


# Each removes far more than a tenth of one table and leaves the other two alone.
SHRUNK = {
    "games": "DELETE FROM games WHERE season = 2019",
    "touchdowns": "DELETE FROM touchdowns WHERE season = 2019",
    "players": "DELETE FROM players WHERE first_season = 2019",
}


@pytest.mark.parametrize("table", SHRUNK)
def test_shrunken_table_needs_a_person(table: str, serving: Path, tmp_path: Path) -> None:
    upload = variant(tmp_path, SHRUNK[table])

    assert f"{table} went from" in refused(serving, upload)
    assert "--accept-shrink" in refused(serving, upload, "--accept-schema-change")

    assert push(serving, upload, "--accept-shrink").code == 0
    assert snapshot(serving) == {"mcp.db": upload, "mcp.db.prev": FIXTURE}


def test_shrink_limit_is_nine_tenths(serving: Path, tmp_path: Path) -> None:
    def without_games(count: int) -> bytes:
        oldest = f"SELECT game_id FROM games ORDER BY game_id LIMIT {count}"
        return variant(tmp_path, f"DELETE FROM games WHERE game_id IN ({oldest})")

    # 480 of 534 games is 89.9%, and 481 is 90.1%.
    assert "games went from 534 to 480, below 90%" in refused(serving, without_games(54))
    assert push(serving, without_games(53)).code == 0


def test_served_file_that_is_not_a_database_needs_a_person(serving: Path, tmp_path: Path) -> None:
    (serving / "mcp.db").write_bytes(b"not a database")
    upload = variant(tmp_path)

    reason = refused(serving, upload)
    assert "being served cannot be read as a database" in reason and "--accept-shrink" in reason
    refused(serving, upload, "--accept-schema-change")

    assert push(serving, upload, "--accept-shrink").code == 0
    assert snapshot(serving) == {"mcp.db": upload, "mcp.db.prev": b"not a database"}


# --- Limits on the transfer --------------------------------------------------------------------


def test_upload_may_be_exactly_the_size_limit_and_no_larger(serving: Path, tmp_path: Path) -> None:
    upload = variant(tmp_path)
    size = len(upload)

    reason = refused(serving, upload, "--max-bytes", str(size - 1))
    assert reason == f"REFUSED: the upload is larger than {size - 1} bytes"

    assert push(serving, upload, "--max-bytes", str(size)).code == 0


def test_oversized_upload_is_cut_off_at_the_size_limit(serving: Path) -> None:
    """The upload is eight times the limit, and no more than that.

    It must never be an endless stream such as /dev/zero. If the limit ever stopped working,
    a script reading a stream without end would take the machine's memory with it, where a
    bounded upload simply fails this test.
    """
    before = snapshot(serving)

    outcome = push(serving, bytes(8_000_000), "--max-bytes", "1000000")

    assert outcome == Outcome(3, "REFUSED: the upload is larger than 1000000 bytes")
    assert snapshot(serving) == before


def test_second_run_while_one_is_in_progress_backs_off(serving: Path, tmp_path: Path) -> None:
    upload = variant(tmp_path)
    before = snapshot(serving)

    with open(serving / ".receive.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # another upload is being received
        outcome = push(serving, upload)

    assert outcome == Outcome(75, "REFUSED: another upload is being received")
    assert snapshot(serving) == before
    assert push(serving, upload).code == 0  # and once that one is done, the next goes through


def test_leftovers_from_dead_runs_are_removed_whatever_their_age(data_dir: Path) -> None:
    """A run only makes these files while it holds the lock, so any that exist are from runs
    that died. Keeping recent ones would let killed runs pile them up."""

    def left_behind(name: str, minutes_ago: int) -> Path:
        path = data_dir / name
        path.write_bytes(b"part of an upload")
        then = time.time() - 60 * minutes_ago
        os.utime(path, (then, then))
        return path

    old = left_behind(".incoming-killed-earlier.tmp", minutes_ago=600)
    recent = left_behind(".incoming-killed-just-now.tmp", minutes_ago=0)
    not_ours = left_behind("notes.tmp", minutes_ago=600)

    assert push(data_dir, FIXTURE).code == 0

    assert not old.exists() and not recent.exists()
    assert not_ours.exists()


def test_recent_leftover_from_a_run_with_the_same_process_id_is_not_in_the_way(
    data_dir: Path,
) -> None:
    """Process ids come round again, and the temporary file is named after one."""

    def leave_a_file_behind() -> None:  # runs as the new process, just before the script does
        (data_dir / f".incoming-{os.getpid()}.tmp").write_bytes(b"part of an upload")

    done = subprocess.run(
        [*COMMAND, str(data_dir)],
        input=FIXTURE,
        capture_output=True,
        timeout=60,
        preexec_fn=leave_a_file_behind,
        check=False,
    )

    assert one_line(done.returncode, done.stdout, done.stderr) == Outcome(0, PUBLISHED_FIXTURE)
    assert snapshot(data_dir) == {"mcp.db": FIXTURE}


def started(data_dir: Path, command: list[str] = COMMAND) -> subprocess.Popen[bytes]:
    """Start a run without sending anything yet. Use it in a `with`, which also ends it."""
    return subprocess.Popen(
        [*command, str(data_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def send_part(process: subprocess.Popen[bytes], data_dir: Path) -> Path:
    """Send the first part of an upload, keep the connection open, and wait until the script
    has started writing it down. Returns the temporary file it is writing to."""
    assert process.stdin
    process.stdin.write(FIXTURE[:200_000])
    process.stdin.flush()
    for _ in range(1000):
        for partial in data_dir.glob(".incoming-*.tmp"):
            if partial.stat().st_size > 0:
                return partial
        time.sleep(0.01)
    raise AssertionError("the script never started writing the upload")


def finished(process: subprocess.Popen[bytes]) -> Outcome:
    assert process.stdout and process.stderr
    code = process.wait(timeout=30)
    return one_line(code, process.stdout.read(), process.stderr.read())


@pytest.mark.parametrize(
    "signum", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=lambda signum: signum.name
)
def test_signal_while_the_upload_arrives_leaves_nothing_behind(
    signum: signal.Signals, serving: Path
) -> None:
    before = snapshot(serving)

    with started(serving) as process:
        partial = send_part(process, serving)
        assert mode(partial) == 0o600  # nobody else reads it before it has been checked
        process.send_signal(signum)
        outcome = finished(process)

    assert outcome == Outcome(75, "REFUSED: stopped by a signal before the upload was complete")
    assert snapshot(serving) == before


def test_several_signals_at_once_still_leave_nothing_behind(serving: Path) -> None:
    """Python calls the handler once for each signal that arrived. Only the first may act, or a
    later one lands in the middle of the tidying up and the temporary file stays."""
    before = snapshot(serving)

    with started(serving) as process:
        send_part(process, serving)
        for signum in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            process.send_signal(signum)
        outcome = finished(process)

    assert outcome == Outcome(75, "REFUSED: stopped by a signal before the upload was complete")
    assert snapshot(serving) == before


# --- The same, with one of the script's limits turned down -------------------------------------

# Loads the script as a module, changes one constant, and runs its main(). Nothing else about
# the run differs: it is still a process of its own, started with -I. (Compiled by hand rather
# than imported, so that no __pycache__ appears beside the script.)
WITH_LIMITS = """
import json, sys, types
script = types.ModuleType("receive_export")
exec(compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec"), script.__dict__)
for name, value in json.loads(sys.argv[2]).items():
    setattr(script, name, value)
sys.exit(script.main(sys.argv[3:]))
"""


def with_limits(**limits: int | dict[str, int]) -> list[str]:
    return [PYTHON, "-I", "-c", WITH_LIMITS, str(SCRIPT), json.dumps(limits)]


def push_with_limits(data_dir: Path, upload: bytes, **limits: int | dict[str, int]) -> Outcome:
    done = subprocess.run(
        [*with_limits(**limits), str(data_dir)],
        input=upload,
        capture_output=True,
        timeout=60,
        check=False,
    )
    return one_line(done.returncode, done.stdout, done.stderr)


def test_stalled_upload_is_given_up_on(serving: Path) -> None:
    before = snapshot(serving)

    with started(serving, with_limits(TRANSFER_SECONDS=1)) as process:
        send_part(process, serving)
        outcome = finished(process)  # the rest never comes, and standard input stays open

    assert outcome == Outcome(75, "REFUSED: no complete upload within 1 seconds")
    assert snapshot(serving) == before


def test_file_that_is_slow_to_check_is_stopped_by_the_kernel(serving: Path, tmp_path: Path) -> None:
    """Looking for a long piece of text inside a longer one that almost contains it is slow,
    and this file asks for that 5,000 times. SQLite counts each search as a single step, so
    the limit on steps never comes into it. With the real limit the run would last a minute
    of processor time; here it is a second."""
    long_text = "replace(hex(zeroblob({})), '0', 'a')"
    slow = f"instr({long_text.format(100_000)} || n, {long_text.format(50_000)} || 'b')"

    done = subprocess.run(
        [*with_limits(CPU_SECONDS=1), str(serving)],
        input=with_index_on(tmp_path, slow, rows=5000),
        capture_output=True,
        timeout=120,
        check=False,
    )

    # Killed outright, so it says nothing: SIGXCPU on macOS, SIGKILL on Linux.
    assert done.returncode in (-signal.SIGXCPU, -signal.SIGKILL)
    assert (done.stdout, done.stderr) == (b"", b"")
    assert (serving / "mcp.db").read_bytes() == FIXTURE

    # It could not tidy up either. The next run does that for it.
    (leftover,) = serving.glob(".incoming-*.tmp")
    assert push(serving, variant(tmp_path)).code == 0
    assert not leftover.exists()


def test_file_that_takes_too_many_steps_to_check_is_refused(serving: Path, tmp_path: Path) -> None:
    before = snapshot(serving)

    outcome = push_with_limits(serving, variant(tmp_path), STEP_LIMIT=0, STEPS_PER_CHECK=1000)

    assert outcome == Outcome(
        3, "REFUSED: the upload cannot be read as a database: it takes too much work to check"
    )
    assert snapshot(serving) == before


def wide_tables(tmp_path: Path, count: int) -> bytes:
    """A healthy file with `count` more tables of 2,000 columns each. Every one costs SQLite
    about 70 KiB of memory just to open the file, and a table is all it is: nothing in it is
    otherwise refused."""
    columns = ", ".join(f"c{n}" for n in range(2000))
    return variant(tmp_path, *(f"CREATE TABLE wide{n} ({columns})" for n in range(count)))


def test_file_that_needs_too_much_memory_to_open_is_refused(serving: Path, tmp_path: Path) -> None:
    """A file far under the size limit can describe a schema that takes gigabytes to load,
    here and then in the server on every call.

    This one is small on purpose. It needs about 10 MiB, and the limit is turned down to 4 MiB
    to meet it. Never prove the point with a file that really needs gigabytes: if the limit
    ever stopped working, that test would take the machine's memory instead of failing.
    """
    upload = wide_tables(tmp_path, 150)
    before = snapshot(serving)

    outcome = push_with_limits(serving, upload, HEAP_BYTES=4 * 1024 * 1024)

    assert outcome == Outcome(3, "REFUSED: the upload needs more than 4 MiB of memory to read")
    assert snapshot(serving) == before
    # The same file under the real limit is fine, so it was the limit that refused it.
    assert push(serving, upload).code == 0


def test_meta_may_hold_a_hundred_rows_and_no_more(serving: Path, tmp_path: Path) -> None:
    assert push(serving, meta_with_rows(tmp_path, 100)).code == 0


def test_tables_the_server_reads_whole_are_capped(serving: Path, tmp_path: Path) -> None:
    """The fixture has 37 teams. The real cap is far above any real export, so it is turned
    down to meet the fixture."""
    before = snapshot(serving)

    outcome = push_with_limits(
        serving, variant(tmp_path), MAX_ROWS={"meta": 100, "teams": 36, "seasons": 1000}
    )

    assert outcome == Outcome(3, "REFUSED: the upload has too many rows in teams (37)")
    assert snapshot(serving) == before


def has_fts5() -> bool:
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
    except sqlite3.OperationalError:
        return False
    finally:
        db.close()
    return True


@pytest.mark.skipif(not has_fts5(), reason="this SQLite cannot make a virtual table to send")
@pytest.mark.parametrize(
    "changes",
    [
        ["CREATE VIRTUAL TABLE extra USING fts5(x)"],
        [
            "ALTER TABLE seasons RENAME TO real_seasons",
            "CREATE VIRTUAL TABLE seasons USING fts5(season, complete)",
        ],
    ],
    ids=["beside the tables", "in place of seasons"],
)
def test_virtual_table_is_refused(changes: list[str], serving: Path, tmp_path: Path) -> None:
    """sqlite_master records a virtual table as a plain table, so the script asks SQLite what
    each object really is. Reading one runs module code over data the uploader wrote."""
    reason = refused(serving, variant(tmp_path, *changes))

    # The second wording is a SQLite built without the module: it cannot open the file at all.
    assert re.search(
        r"holds a view, a trigger or a virtual table"
        r"|no table named seasons \(a view or a virtual table does not count\)"
        r"|cannot be read as a database: no such module",
        reason,
    ), reason


# Runs in a process of its own. The script's way of opening a file puts SQLite's memory limit
# on the whole process, for good, so it must never be called inside the test run itself.
HOW_IT_OPENS = """
import json, sqlite3, sys, types
script = types.ModuleType("receive_export")
exec(compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec"), script.__dict__)
db = script._open(sys.argv[2])
seen = {
    "trusted_schema": db.execute("PRAGMA trusted_schema").fetchone()[0],
    "largest_value": db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH),
    "heap_limit": db.execute("PRAGMA hard_heap_limit").fetchone()[0],
    "integrity": db.execute("PRAGMA integrity_check").fetchall(),
}
try:
    db.execute("DELETE FROM meta")
    seen["write"] = "allowed"
except sqlite3.OperationalError as error:
    seen["write"] = str(error)
db.close()
print(json.dumps(seen))
"""


def test_database_files_are_opened_without_trusting_them(tmp_path: Path) -> None:
    path = tmp_path / "copy.db"
    shutil.copyfile(FIXTURE_DB, path)

    done = subprocess.run(
        [PYTHON, "-I", "-c", HOW_IT_OPENS, str(SCRIPT), str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    seen = json.loads(done.stdout)

    assert seen["trusted_schema"] == 0
    assert seen["largest_value"] == 1_000_000
    assert seen["heap_limit"] == 16 * 1024 * 1024
    assert seen["integrity"] == [["ok"]]
    assert "readonly" in seen["write"]
    assert list(tmp_path.iterdir()) == [path]  # no journal or lock file appeared beside it


# --- The lock and the swap, where the disk does not behave --------------------------------------


def test_lock_file_is_private(data_dir: Path) -> None:
    """The server's own user can read this directory. It must not be able to hold the lock."""
    assert push(data_dir, FIXTURE).code == 0

    assert mode(data_dir / ".receive.lock") == 0o600


def test_link_planted_as_the_lock_file_is_not_followed(serving: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "something-else"
    elsewhere.write_bytes(b"keep me")
    (serving / ".receive.lock").symlink_to(elsewhere)

    outcome = push(serving, variant(tmp_path))

    assert outcome == Outcome(3, "REFUSED: unexpected error: OSError")
    assert elsewhere.read_bytes() == b"keep me"
    assert (serving / "mcp.db").read_bytes() == FIXTURE


def load_script() -> ModuleType:
    """The script as a module in this process, for the swap alone.

    Never call its main() from here: that would put a processor-time limit on the test run
    itself. And never anything that opens a database: that would put SQLite's memory limit
    on the test run, and it cannot be lifted again.
    """
    module = ModuleType("receive_export")
    exec(compile(SCRIPT.read_text(encoding="utf-8"), str(SCRIPT), "exec"), module.__dict__)
    return module


def swap_in(script: ModuleType, serving: Path) -> None:
    incoming = serving / ".incoming-1.tmp"
    incoming.write_bytes(b"the new file")
    script._publish(incoming, serving / "mcp.db", serving / ".incoming-1-prev.tmp")


def test_old_file_is_kept_as_a_copy_where_hard_links_are_refused(
    serving: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = load_script()

    def no_links(*args: object, **kwargs: object) -> None:
        raise PermissionError("hard links are not allowed here")

    monkeypatch.setattr(script.os, "link", no_links)

    swap_in(script, serving)

    assert snapshot(serving) == {"mcp.db": b"the new file", "mcp.db.prev": FIXTURE}


def test_publish_stands_when_the_directory_cannot_be_synced(
    serving: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By then the new file is being served. Reporting a refusal would say the opposite."""
    script = load_script()
    sync = script._fsync

    def sync_files_only(path: Path) -> None:
        if path.is_dir():
            raise OSError("this directory cannot be synced")
        sync(path)

    monkeypatch.setattr(script, "_fsync", sync_files_only)

    swap_in(script, serving)  # does not raise

    assert snapshot(serving) == {"mcp.db": b"the new file", "mcp.db.prev": FIXTURE}


# --- How it is called --------------------------------------------------------------------------


def test_surprise_is_reported_by_its_name_and_never_as_a_traceback(data_dir: Path) -> None:
    (data_dir / "mcp.db").mkdir()  # something no check was written for

    outcome = push(data_dir, FIXTURE)  # which fails on a traceback, or on a second line

    assert outcome == Outcome(3, "REFUSED: unexpected error: IsADirectoryError")
    assert sorted(path.name for path in data_dir.iterdir()) == [".receive.lock", "mcp.db"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write to any directory")
def test_directory_it_may_not_write_to_is_reported_the_same_way(serving: Path) -> None:
    serving.chmod(0o555)
    try:
        outcome = push(serving, FIXTURE)
    finally:
        serving.chmod(0o755)

    assert outcome == Outcome(3, "REFUSED: unexpected error: PermissionError")
    assert snapshot(serving) == {"mcp.db": FIXTURE}


def test_nothing_in_the_environment_changes_what_it_does(serving: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    planted = tmp_path / "planted"
    elsewhere.mkdir()
    planted.mkdir()
    (planted / "hashlib.py").write_text("raise SystemExit('a planted module was imported')\n")
    hostile = {
        # What the caller asked sshd to run. The forced command runs instead, and ignores it.
        "SSH_ORIGINAL_COMMAND": f"receive-export --accept-shrink --max-bytes 1 {elsewhere}",
        "PYTHONPATH": str(planted),
        "PYTHONHOME": str(planted),
        "TMPDIR": str(elsewhere),
        "SQLITE_TMPDIR": str(elsewhere),
        # Eleven hours behind UTC. Read as local time, a file exported just now would seem to
        # come from the future.
        "TZ": "Pacific/Pago_Pago",
        "LC_ALL": "C",
    }

    shrunk = variant(tmp_path, SHRUNK["games"])
    assert "--accept-shrink" in refused(serving, shrunk, env=hostile)

    newer = variant(tmp_path, exported_at=ahead(minutes=2))
    assert push(serving, newer, env=hostile).code == 0
    assert snapshot(serving) == {"mcp.db": newer, "mcp.db.prev": FIXTURE}
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["{dir}", "{dir}"],
        ["{dir}/missing"],
        ["{dir}/mcp.db"],
        ["--help", "{dir}"],
        ["--accept-everything", "{dir}"],
        ["--accept-shr", "{dir}"],
        ["--max-bytes", "{dir}"],
        ["--max-bytes", "plenty", "{dir}"],
        ["--max-bytes", "0", "{dir}"],
    ],
    ids=" ".join,
)
def test_bad_usage_is_reported_in_one_line_and_does_nothing(
    arguments: list[str], serving: Path, tmp_path: Path
) -> None:
    arguments = [argument.format(dir=serving) for argument in arguments]

    outcome = run(arguments, variant(tmp_path))

    assert outcome.code == 64
    assert outcome.message.startswith(
        "REFUSED: usage: receive-export [--accept-schema-change] [--accept-shrink]"
        " [--max-bytes N] DATA_DIR ("
    )
    assert list(serving.iterdir()) == [serving / "mcp.db"]  # not even the lock file
    assert (serving / "mcp.db").read_bytes() == FIXTURE


def test_script_runs_on_a_host_that_has_nothing_but_python() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert source.startswith("#!/usr/bin/python3 -I\n")
    assert os.access(SCRIPT, os.X_OK)

    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.module and node.level == 0
            imported.add(node.module.split(".")[0])
    assert imported <= sys.stdlib_module_names
