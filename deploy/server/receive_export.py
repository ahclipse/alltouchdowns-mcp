#!/usr/bin/python3 -I
"""Receive a pushed mcp.db on the server host, check it, and swap it into place.

The machine that builds the database pushes each new file here over ssh. Its key can do one
thing on this host, which is to run this script with the file on standard input. sshd forces
that with a line in authorized_keys of this shape (the address and directory are examples):

    restrict,from="203.0.113.10",command="/usr/local/bin/receive-export /srv/REPLACE_ME" ...

Whatever the caller asked to run instead is ignored. The script acts on its own arguments and
on the bytes it is sent, and on nothing else: it reads no environment variable, and the -I on
the first line stops Python from reading any either.

    receive-export [--accept-schema-change] [--accept-shrink] [--max-bytes N] DATA_DIR

The two --accept options are for a person running it by hand. They never belong in the forced
command.

What it does, in order:
  1. Takes a lock in DATA_DIR, so two uploads cannot interleave.
  2. Removes any temporary file that a killed run left behind.
  3. Copies standard input to a temporary file in DATA_DIR, up to a size limit and a deadline.
  4. If those are the bytes already being served, says "unchanged" and stops.
  5. Checks that the file is a whole, healthy export, holds only tables and indexes, and is
     not dated in the future.
  6. Checks it against the file being served: it must be newer, have the same schema version,
     and not have lost more than a tenth of its games, touchdowns or players.
  7. Renames it over DATA_DIR/mcp.db, keeping the old file as mcp.db.prev.

A refused upload changes nothing, and the server keeps reading the file it had. The rename is
atomic: a reader that has the old file open keeps reading it, and the next open sees the new
one.

It prints exactly one line, and sends the same line to syslog:

    [receive-export 2026-01-31T12:00:00Z] published exported_at=... data_through=... games=...
        touchdowns=... players=... bytes=...        (all on the one line)
    [receive-export 2026-01-31T12:00:00Z] unchanged exported_at=...
    [receive-export 2026-01-31T12:00:00Z] REFUSED: <reason>

Exit codes:
    0   published, or unchanged
    3   refused; needs a person to look
    64  bad usage
    75  busy, timed out, or stopped by a signal; a later push may succeed

A run the kernel ends outright prints no line and has none of these codes. The designed case
is a file built to make the checks take more than a minute of processor time (see
CPU_SECONDS); a kill for any other reason looks the same. Nothing is published, and step 2 of
the next run removes what it left.

Standard library only, on purpose: this host has no copy of the server's code to import.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import resource
import shutil
import signal
import sqlite3
import sys
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple, NoReturn
from urllib.parse import quote

EXIT_OK = 0
EXIT_REFUSED = 3
EXIT_USAGE = 64
EXIT_BUSY = 75

USAGE = "receive-export [--accept-schema-change] [--accept-shrink] [--max-bytes N] DATA_DIR"
STAMP = "%Y-%m-%dT%H:%M:%SZ"

DEFAULT_MAX_BYTES = 64 * 1024 * 1024
TRANSFER_SECONDS = 180  # an upload that has not fully arrived by then has stalled
CLOCK_ALLOWANCE_MINUTES = 10  # how far ahead of this host's clock a file may be dated
MIN_KEPT_PERCENT = 90

SQLITE_HEADER = b"SQLite format 3\x00"
TABLES = ("meta", "games", "touchdowns", "players", "seasons", "teams")
META_KEYS = ("schema_version", "exported_at", "data_through")
MUST_NOT_SHRINK = ("games", "touchdowns", "players")

# Limits on what a hostile file can cost this host, and the server that would open it for
# every call afterwards. A real export comes nowhere near any of them.
#
# Work. The first counts the steps SQLite takes, as the server does for its own queries. A
# count cannot see how long one step takes, so the second is enforced by the kernel: it ends
# the run after this much processor time, whatever the file contains.
STEP_LIMIT = 200_000_000  # the two-season test fixture takes about 200,000
STEPS_PER_CHECK = 100_000
CPU_SECONDS = 60
# Memory. A file far under the size limit can still describe a schema that takes gigabytes
# just to load. SQLite is told to stop at HEAP_BYTES, and a file it cannot open inside that is
# refused. The kernel's limit on the whole process is the backstop, on Linux, where it is
# enforced. MAX_VALUE_BYTES is the largest single value SQLite will build while it works.
HEAP_BYTES = 16 * 1024 * 1024  # a full export needs under 4 MiB
ADDRESS_SPACE_BYTES = 512 * 1024 * 1024
MAX_VALUE_BYTES = 1_000_000
# The server reads these tables whole, so a file may not hold more of them than this. A real
# export has about a dozen facts, under forty teams and one row a season.
MAX_ROWS = {"meta": 100, "teams": 1000, "seasons": 1000}

# The signals that may end a run early. See `_interruptible`.
_SIGNALS = (signal.SIGALRM, signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


class Stop(Exception):
    """Ends the run with a refusal. Nothing is published."""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class Facts(NamedTuple):
    """What a database file says about itself."""

    schema_version: str
    exported_at: datetime
    data_through: str
    rows: dict[str, int]


def main(argv: Sequence[str]) -> int:
    # These signals wait from here to the end of the run, except while the upload is arriving.
    signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
    with suppress(ValueError, OSError):  # refused only when a tighter limit is already set
        resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS))
    if sys.platform == "linux":  # macOS accepts this limit and does not enforce it
        with suppress(ValueError, OSError):
            resource.setrlimit(resource.RLIMIT_AS, (ADDRESS_SPACE_BYTES, ADDRESS_SPACE_BYTES))
    try:
        return _say(EXIT_OK, receive(_parse_args(argv)))
    except Stop as stop:
        return _say(stop.code, f"REFUSED: {stop.reason}")
    except Exception as error:  # the caller is never shown a traceback
        return _say(EXIT_REFUSED, f"REFUSED: unexpected error: {type(error).__name__}")


def receive(args: argparse.Namespace) -> str:
    """Do the whole job and return the line to report. Raises `Stop` to refuse."""
    data_dir: Path = args.data_dir
    served = data_dir / "mcp.db"
    incoming = data_dir / f".incoming-{os.getpid()}.tmp"
    spare = data_dir / f".incoming-{os.getpid()}-prev.tmp"

    with _single_run(data_dir):
        _remove_stale_uploads(data_dir)
        try:
            with _interruptible(TRANSFER_SECONDS):
                digest, size = _read_upload(incoming, args.max_bytes)

            if served.exists() and _sha256(served) == digest:
                old = _served_facts(served)
                return f"unchanged exported_at={_stamp(old.exported_at) if old else 'unknown'}"

            new = _check_upload(incoming, size)
            if served.exists():
                _compare_with_served(new, _served_facts(served), args)
            _publish(incoming, served, spare)
        finally:
            incoming.unlink(missing_ok=True)
            spare.unlink(missing_ok=True)

    return (
        f"published exported_at={_stamp(new.exported_at)} data_through={_word(new.data_through)}"
        f" games={new.rows['games']} touchdowns={new.rows['touchdowns']}"
        f" players={new.rows['players']} bytes={size}"
    )


# --- Steps 1 to 3: one run at a time, and the upload on disk ----------------------------------


@contextmanager
def _single_run(data_dir: Path) -> Iterator[None]:
    # O_NOFOLLOW and no truncation: a link planted under this name must not point the lock at
    # another file. 0600: only this account can open it, so nothing else can hold the lock.
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
    lock = os.open(data_dir / ".receive.lock", flags, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop(EXIT_BUSY, "another upload is being received") from None
        yield
    finally:
        os.close(lock)


def _remove_stale_uploads(data_dir: Path) -> None:
    """A run that was killed outright cannot tidy up, so the next run does it.

    Every such file, whatever its age. These files are only made while the lock is held, and
    this run holds it, so any that exist belong to runs that are dead. Waiting an hour would
    let a caller who can get runs killed fill the disk in the meantime.
    """
    for leftover in data_dir.glob(".incoming-*.tmp"):
        leftover.unlink(missing_ok=True)


@contextmanager
def _interruptible(seconds: int) -> Iterator[None]:
    """Let the deadline, or a signal, stop the run cleanly while it waits for the upload.

    Only inside this block. Before and after it these signals are held back (see `main`), so
    nothing can cut the checks or the swap short, and what a run reports is what it did.
    """

    stopping = False

    def stop(signum: int, frame: object) -> None:
        # One is enough. Several signals can arrive together, and Python then calls this once
        # for each: every call after the first does nothing, so none of them lands in the
        # middle of the tidying up. Holding the rest back covers any that arrive later.
        nonlocal stopping
        if stopping:
            return
        stopping = True
        signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
        if signum == signal.SIGALRM:
            raise Stop(EXIT_BUSY, f"no complete upload within {seconds} seconds")
        raise Stop(EXIT_BUSY, "stopped by a signal before the upload was complete")

    for signum in _SIGNALS:
        signal.signal(signum, stop)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, _SIGNALS)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)


def _read_upload(incoming: Path, max_bytes: int) -> tuple[str, int]:
    """Copy standard input to `incoming`. Returns its SHA-256 and its size in bytes."""
    # This run holds the lock, so a file of this name can only be left from a dead run that
    # happened to have the same process id.
    incoming.unlink(missing_ok=True)
    digest, size = hashlib.sha256(), 0
    # O_EXCL: the file is new and ours. 0600: nobody else reads it before it has been checked.
    with open(os.open(incoming, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        while chunk := os.read(0, 65536):
            size += len(chunk)
            if size > max_bytes:  # checked before writing, so the disk never holds more
                raise Stop(EXIT_REFUSED, f"the upload is larger than {max_bytes} bytes")
            file.write(chunk)
            digest.update(chunk)
    if size == 0:
        raise Stop(EXIT_REFUSED, "the upload was empty")
    return digest.hexdigest(), size


def _sha256(path: Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


# --- Steps 5 and 6: is this a file worth serving? ---------------------------------------------


def _open(path: Path) -> sqlite3.Connection:
    """Open a database file the way the server does, trusting nothing inside it."""
    # immutable=1: no locks, and no journal files beside it. mode=ro refuses any write.
    db = sqlite3.connect(f"file:{quote(str(path))}?mode=ro&immutable=1", uri=True)
    # Before anything reads the file. The limit covers the whole process and can only be
    # lowered, which suits a script that runs once. SQLite answers with the limit now in force.
    in_force = db.execute(f"PRAGMA hard_heap_limit={HEAP_BYTES}").fetchone()
    if in_force != (HEAP_BYTES,):
        db.close()
        raise Stop(EXIT_REFUSED, "this host's SQLite cannot limit its memory; nothing was checked")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    # The file's own views, triggers and constraints may not call anything with side effects.
    db.execute("PRAGMA trusted_schema=OFF")
    checks_left = STEP_LIMIT // STEPS_PER_CHECK

    def over_the_limit() -> bool:
        nonlocal checks_left
        checks_left -= 1
        return checks_left < 0

    # SQLite calls this every STEPS_PER_CHECK steps and abandons the query when it returns true.
    db.set_progress_handler(over_the_limit, STEPS_PER_CHECK)
    return db


def _read_facts(db: sqlite3.Connection) -> Facts:
    meta = dict(db.execute("SELECT key, value FROM meta WHERE key IN (?, ?, ?)", META_KEYS))
    if missing := [key for key in META_KEYS if not isinstance(meta.get(key), str)]:
        raise Stop(EXIT_REFUSED, f"its meta table has no text value for {', '.join(missing)}")
    try:
        exported_at = datetime.strptime(meta["exported_at"], STAMP).replace(tzinfo=UTC)
    except ValueError:
        raise Stop(
            EXIT_REFUSED, "its exported_at is not a time like 2026-01-31T12:00:00Z"
        ) from None
    rows = {
        table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in TABLES
        if table != "meta"
    }
    return Facts(meta["schema_version"], exported_at, meta["data_through"], rows)


def _check_upload(path: Path, size: int) -> Facts:
    """Refuse anything that is not a whole, healthy export. Returns what the file holds."""
    with open(path, "rb") as file:
        header = file.read(100)
    if not header.startswith(SQLITE_HEADER):
        raise Stop(EXIT_REFUSED, "the upload is not a SQLite database")

    # A whole file is exactly as long as its own header says: page size (where 1 is how the
    # header writes 65536) times page count. SQLite itself would accept a file cut short
    # inside its last page, and a dropped connection is the likeliest failure there is.
    page_size = int.from_bytes(header[16:18], "big")
    described = (65536 if page_size == 1 else page_size) * int.from_bytes(header[28:32], "big")
    if described != size:
        raise Stop(
            EXIT_REFUSED,
            f"the upload is {size} bytes but its header describes {described}; was it cut short?",
        )

    try:
        with closing(_open(path)) as db:
            # Ordinary tables and their indexes, as the export writes them, and nothing else.
            # A view, a trigger or a virtual table could make the queries below, and every
            # query the server runs later, do anything at all. SQLite is asked what each
            # object is: sqlite_master records a virtual table as a plain "table".
            kinds = dict(
                db.execute("SELECT name, type FROM pragma_table_list WHERE schema = 'main'")
            )
            if missing := [table for table in TABLES if kinds.get(table) != "table"]:
                raise Stop(
                    EXIT_REFUSED,
                    f"the upload has no table named {', '.join(missing)}"
                    " (a view or a virtual table does not count)",
                )
            triggers = db.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger'"
            ).fetchone()[0]
            if triggers or any(kind != "table" for kind in kinds.values()):
                raise Stop(
                    EXIT_REFUSED,
                    "the upload holds a view, a trigger or a virtual table;"
                    " an export has only tables and indexes",
                )
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise Stop(EXIT_REFUSED, "the upload fails SQLite's integrity check")
            facts = _read_facts(db)
            meta_rows = db.execute("SELECT COUNT(*) FROM meta").fetchone()[0]
    except MemoryError:
        raise Stop(
            EXIT_REFUSED,
            f"the upload needs more than {HEAP_BYTES // (1024 * 1024)} MiB of memory to read",
        ) from None
    except sqlite3.Error as error:
        why = "it takes too much work to check" if "interrupted" in str(error) else str(error)
        raise Stop(EXIT_REFUSED, f"the upload cannot be read as a database: {why}") from None

    counts = {**facts.rows, "meta": meta_rows}
    if crowded := [
        f"{table} ({counts[table]})" for table, most in MAX_ROWS.items() if counts[table] > most
    ]:
        raise Stop(EXIT_REFUSED, f"the upload has too many rows in {', '.join(crowded)}")

    if facts.exported_at > datetime.now(UTC) + timedelta(minutes=CLOCK_ALLOWANCE_MINUTES):
        raise Stop(
            EXIT_REFUSED,
            f"its exported_at {_stamp(facts.exported_at)} is more than {CLOCK_ALLOWANCE_MINUTES}"
            " minutes ahead of this host's clock",
        )
    if empty := [table for table, count in facts.rows.items() if count < 1]:
        raise Stop(EXIT_REFUSED, f"the upload has no rows in {', '.join(empty)}")
    return facts


def _served_facts(served: Path) -> Facts | None:
    """What the file being served holds, or None if it cannot be read as a database."""
    try:
        with closing(_open(served)) as db:
            return _read_facts(db)
    except (sqlite3.Error, MemoryError, Stop):
        return None


def _compare_with_served(new: Facts, old: Facts | None, args: argparse.Namespace) -> None:
    """History only grows, apart from small corrections. Anything else needs a person."""
    if old is None:
        if args.accept_shrink:
            return
        raise Stop(
            EXIT_REFUSED,
            "the mcp.db being served cannot be read as a database, so a person must look;"
            " running this by hand with --accept-shrink replaces it",
        )
    if new.exported_at <= old.exported_at:
        raise Stop(
            EXIT_REFUSED,
            f"its exported_at {_stamp(new.exported_at)} is not later than"
            f" {_stamp(old.exported_at)}, which is being served",
        )
    if new.schema_version != old.schema_version and not args.accept_schema_change:
        raise Stop(
            EXIT_REFUSED,
            f"schema_version went from {_word(old.schema_version)} to"
            f" {_word(new.schema_version)}; a person can allow that with --accept-schema-change",
        )
    for table in MUST_NOT_SHRINK:
        before, after = old.rows[table], new.rows[table]
        if after * 100 < before * MIN_KEPT_PERCENT and not args.accept_shrink:
            raise Stop(
                EXIT_REFUSED,
                f"{table} went from {before} to {after}, below {MIN_KEPT_PERCENT}% of what is"
                " being served; a person can allow that with --accept-shrink",
            )


# --- Step 7: the swap -------------------------------------------------------------------------


def _publish(incoming: Path, served: Path, spare: Path) -> None:
    """Rename the checked upload over mcp.db, keeping the old file as mcp.db.prev."""
    os.chmod(incoming, 0o644)  # the server runs as a different user
    _fsync(incoming)  # on disk before it takes the name, so a power cut cannot leave half a file
    if served.exists():
        # A second name for the old file, not a copy: it costs nothing, and mcp.db is never
        # missing while it is made.
        spare.unlink(missing_ok=True)
        try:
            os.link(served, spare)
        except OSError:  # a filesystem without hard links: keep a copy instead
            shutil.copyfile(served, spare)
        os.replace(spare, served.with_name("mcp.db.prev"))
    os.replace(incoming, served)
    # Makes the renames themselves survive a power cut. If it fails the new file is being
    # served all the same, and reporting a refusal then would say the opposite of what happened.
    with suppress(OSError):
        _fsync(served.parent)


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# --- Arguments and reporting ------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise Stop(EXIT_USAGE, f"usage: {USAGE} ({message})")


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--accept-schema-change", action="store_true")
    parser.add_argument("--accept-shrink", action="store_true")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("data_dir", type=Path)
    args = parser.parse_args(argv)
    if args.max_bytes < 1:
        parser.error("--max-bytes must be at least 1")
    if not args.data_dir.is_dir():
        parser.error("DATA_DIR is not a directory")
    return args


def _stamp(moment: datetime) -> str:
    return moment.strftime(STAMP)


def _word(text: str) -> str:
    """A value taken from a database file, made safe to quote in the report."""
    return re.sub(r"[^0-9A-Za-z:._-]", "?", text)[:40]


def _say(code: int, message: str) -> int:
    """Report the outcome: one line to the caller, and the same line to syslog."""
    # A reason can quote SQLite, which can quote the upload. Only plain characters go out, so
    # a file cannot add lines of its own to the log.
    plain = "".join(c if " " <= c <= "~" else "?" for c in message)[:400]
    line = f"[receive-export {_stamp(datetime.now(UTC))}] {plain}"
    with suppress(Exception):  # a host without syslog must not fail the run
        import syslog

        syslog.syslog(syslog.LOG_INFO if code == EXIT_OK else syslog.LOG_ERR, line)
    with suppress(OSError):  # the caller may have gone away
        os.write(1, f"{line}\n".encode())
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
