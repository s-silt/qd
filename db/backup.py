"""Offline snapshots. Data, including encrypted values, stays in SQLite format."""

import os
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path


_CORE_TABLES = {"user", "tpl", "task", "tasklog"}
_USER_ROWS = {
    "user": "id = :owner",
    "tpl": """userid = :owner OR (
        (userid IS NULL OR userid = 0) AND public = 1 AND
        id IN (SELECT tplid FROM task WHERE userid = :owner)
    )""",
    "task": "userid = :owner",
    "tasklog": "taskid IN (SELECT id FROM task WHERE userid = :owner)",
    "notepad": "userid = :owner",
}


def _account_snapshot(source, snapshot, user_id):
    """Copy account records into a fresh database without writing other users' pages."""
    if not source.execute("SELECT 1 FROM user WHERE id = ?", (user_id,)).fetchone():
        raise ValueError(f"unknown user ID {user_id}")
    # Retain the QD schema, including currently empty tables and their indexes.
    tables = dict(source.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
    ))
    for ddl in tables.values():
        snapshot.execute(ddl)
    for table, condition in _USER_ROWS.items():
        if table not in tables:
            continue
        rows = source.execute(f'SELECT * FROM "{table}" WHERE {condition}', {"owner": user_id})
        columns = ", ".join('"' + col[0].replace('"', '""') + '"' for col in rows.description)
        params = ", ".join("?" for _ in rows.description)
        snapshot.executemany(f'INSERT INTO "{table}" ({columns}) VALUES ({params})', rows)
    if "site" in tables:
        # A restored account needs the site policy row. Subscription URLs and
        # credentials are instance-wide, so leave the repository list empty.
        available = {col[1] for col in source.execute("PRAGMA table_info(site)")}
        columns = [key for key in ("id", "regEn", "MustVerifyEmailEn", "logDay") if key in available]
        row = source.execute(f"SELECT {', '.join(columns)} FROM site WHERE id=1").fetchone()
        if row:
            if "repos" in available:
                columns.append("repos")
                row += ('{"repos":[],"lastupdate":0}',)
            params = ", ".join("?" for _ in columns)
            snapshot.execute(f"INSERT INTO site ({', '.join(columns)}) VALUES ({params})", row)
    for (ddl,) in source.execute("SELECT sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"):
        snapshot.execute(ddl)
    snapshot.commit()


def _write_snapshot(source, destination, overwrite):
    # Reserve new paths atomically. Existing SQLite readers and WAL files are
    # coordinated by the backup transaction on the destination connection.
    try:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if not overwrite:
            raise FileExistsError(f"destination already exists: {destination} (use --force)") from None
        created = False
    else:
        os.close(fd)
        created = True

    busy_since = None

    def check_busy(status, remaining, total):
        nonlocal busy_since
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if busy_since is None:
                busy_since = time.monotonic()
            elif time.monotonic() - busy_since >= 5:
                raise sqlite3.OperationalError(f"destination is busy: {destination}")
        else:
            busy_since = None

    try:
        with closing(sqlite3.connect(destination.as_uri() + "?mode=rw", uri=True)) as target:
            source.backup(target, pages=256, progress=check_busy, sleep=0.1)
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise


def copy_database(source, destination, *, overwrite=False, user_id=None):
    """Copy the committed SQLite snapshot without relying on any particular ORM schema."""
    source, destination = Path(source).resolve(strict=True), Path(destination).absolute()
    if destination.exists() and source.samefile(destination):
        raise ValueError("source and destination refer to the same file")
    with ExitStack() as resources:
        db = resources.enter_context(closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)))
        # Validate the exact read transaction that backup() will consume.
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not _CORE_TABLES <= tables:
            raise ValueError("source is missing the QD user, tpl, task or tasklog table")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("source SQLite integrity check failed")
        if user_id is not None:
            subset = resources.enter_context(closing(sqlite3.connect(":memory:")))
            _account_snapshot(db, subset, int(user_id))
            db = subset
        _write_snapshot(db, destination, overwrite)


class DBnew:
    """Historical account-export entry point for the application's SQLite backend."""

    def __init__(self, path):
        self.path = path

    def new(self, userid, maindb):
        from db import DB
        from db.basedb import engine

        if not isinstance(getattr(maindb, "db", maindb), DB):
            raise TypeError("maindb must provide a QD database")
        if engine.url.get_backend_name() != "sqlite" or engine.url.database in (None, "", ":memory:"):
            raise ValueError("offline backup requires a file-backed SQLite database")
        copy_database(engine.url.database, self.path, user_id=int(userid))
        print("OK")
