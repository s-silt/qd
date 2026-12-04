"""Exercise the CLI against a migrated QD database using synthetic user records."""

import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
OFFLINE_ENV = dict(
    os.environ, DB_TYPE="sqlite3", AES_KEY="backup-fixture", COOKIE_SECRET="backup-fixture",
    PBKDF2_ITERATIONS="1000", PYTHONUTF8="1",
)


def run_python(*args, check=True):
    return subprocess.run(
        [sys.executable, *map(str, args)], cwd=ROOT, env=OFFLINE_ENV, capture_output=True,
        text=True, encoding="utf-8", check=check, timeout=30,
    )


def cli(*args, check=True):
    return run_python(ROOT / "backup.py", *args, check=check)


def bind_isolated_db(path):
    # Bind the ORM in a separate process before its engine has been imported.
    import config
    config.sqlite3.path = str(path)


async def seed(path):
    bind_isolated_db(path)
    from db.basedb import engine
    from run import _init_database

    db = await _init_database(logging.getLogger(__name__))
    try:
        for owner in ("first", "second"):
            email = owner + "@example.invalid"
            await db.user.add(email, "demo-password", "127.0.0.1")
            user = await db.user.get(email=email, fields=("id",))
            uid = user["id"]
            encrypted = await db.user.encrypt(uid, {"unicode": "备份", "binary": b"\x00\xff"})
            template = await db.tpl.add(uid, encrypted, encrypted, encrypted, encrypted)
            task = await db.task.add(template, uid, encrypted)
            await db.tasklog.add(task, True, owner)
            await db.notepad.add(dict(userid=uid, notepadid=1, content=owner))
        public_data = await db.user.encrypt(0, ["shared"])
        shared = await db.tpl.add(None, public_data, public_data, public_data, public_data)
        await db.tpl.mod(shared, public=1)
        await db.task.add(shared, 1, await db.user.encrypt(1, {"shared": True}))
        await db.site.mod(1, repos='{"repos":[{"repourl":"private-mirror"}]}')
        await db.flush()
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    path = tmp_path_factory.mktemp("qd-backup") / "source.db"
    run_python("-c", "import asyncio,sys; from tests.test_backup_cli import seed; asyncio.run(seed(sys.argv[1]))", path)
    return path


def logical_snapshot(conn):
    return list(conn.iterdump()), conn.execute("PRAGMA user_version").fetchone()


async def read_restored_task(path):
    bind_isolated_db(path)
    from db import DB
    from db.basedb import engine

    db = DB()
    try:
        task = await db.task.get(1, fields=("userid", "init_env"))
        assert await db.user.decrypt(task["userid"], task["init_env"]) == {
            "unicode": "备份", "binary": b"\x00\xff",
        }
    finally:
        await engine.dispose()


def test_export_and_restore_full_wal_database(seeded, tmp_path):
    source = tmp_path / "original #1.db"
    archive = tmp_path / "备份.db"
    restored = tmp_path / "restored.db"
    shutil.copyfile(seeded, source)
    with closing(sqlite3.connect(source)) as live:
        assert live.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("PRAGMA user_version=812")
        live.execute("INSERT INTO tasklog(taskid,success,ctime,msg) VALUES (1,0,100,'WAL-only row')")
        live.commit()
        assert source.with_name(source.name + "-wal").stat().st_size > 0
        expected = logical_snapshot(live)
        live.execute("UPDATE tasklog SET msg='uncommitted'")
        assert cli("export", source, archive).stdout.strip() == "OK"
    with closing(sqlite3.connect(restored)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE obsolete (value TEXT)")
        db.commit()
        assert cli("restore", archive, restored, "--force").stdout.strip() == "OK"
        assert logical_snapshot(db) == expected
    with closing(sqlite3.connect(archive)) as db:
        assert logical_snapshot(db) == expected
    run_python(
        "-c", "import asyncio,sys; from tests.test_backup_cli import read_restored_task; "
        "asyncio.run(read_restored_task(sys.argv[1]))", restored,
    )


def legacy_export(source, dest):
    bind_isolated_db(source)
    from backup import DBnew
    from db import DB
    DBnew(dest).new("1", SimpleNamespace(db=DB()))


def test_historical_user_export_keeps_user_keys_and_scopes_rows(seeded, tmp_path):
    archive = tmp_path / "account.db"
    run_python(
        "-c", "import sys; from tests.test_backup_cli import legacy_export; legacy_export(*sys.argv[1:])",
        seeded, archive,
    )
    with closing(sqlite3.connect(archive)) as db, closing(sqlite3.connect(seeded)) as original:
        for table, condition in (("user", "id=1"), ("tpl", "id IN (1,3)"), ("task", "userid=1"),
                                 ("tasklog", "taskid=1"), ("notepad", "userid=1")):
            assert db.execute(f"SELECT * FROM {table} ORDER BY id").fetchall() == original.execute(
                f"SELECT * FROM {table} WHERE {condition} ORDER BY id"
            ).fetchall()
        assert db.execute("SELECT id FROM site").fetchall() == [(1,)]
        contents = archive.read_bytes()
        assert b"private-mirror" not in contents
        assert b"second@example.invalid" not in contents


def test_cli_errors_preserve_existing_data(seeded, tmp_path):
    target = tmp_path / "existing.db"
    corrupt = tmp_path / "bad.db"
    archive = tmp_path / "archive.db"
    target.write_bytes(b"leave this file alone")
    corrupt.write_bytes(b"not a SQLite database")
    for args in (("export", seeded, target), ("restore", corrupt, target, "--force"),
                 ("export", seeded, target, "--user", "9999", "--force")):
        assert cli(*args, check=False).returncode != 0
        assert target.read_bytes() == b"leave this file alone"
    assert cli("export", seeded, seeded, "--force", check=False).returncode != 0
    assert cli("restore", tmp_path / "missing.db", archive, check=False).returncode != 0
    assert not archive.exists()
