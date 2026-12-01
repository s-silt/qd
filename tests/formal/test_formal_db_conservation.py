"""Domain E Formal Verification: Database migration index retention & auth hash conservation."""

from __future__ import annotations

import asyncio
import logging

import aiosqlite
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_scoped_session, create_async_engine
from sqlalchemy.orm import sessionmaker

import config
from db import basedb
import db.user as user_mod
from run import _init_database


@pytest.mark.asyncio
async def test_formal_db_converter_preserves_unique_indexes_and_user_mod_syncs_md5(tmp_path, monkeypatch) -> None:
    """Counterexamples E1/E2: DBconverter preserves ix_user_email/ix_user_nickname and User.mod keeps password_md5 synced."""
    db_file = tmp_path / "domain_e.db"
    monkeypatch.setattr(config.sqlite3, "path", str(db_file))
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setattr(basedb, "engine", engine)
    monkeypatch.setattr(
        basedb,
        "async_session",
        async_scoped_session(sessionmaker(engine, class_=AsyncSession, expire_on_commit=False), scopefunc=asyncio.current_task),
    )

    try:
        db = await _init_database(logging.getLogger(__name__))

        # E1: Check SQLite schema indexes remain present after _init_database / DBconverter completes
        async with aiosqlite.connect(str(db_file)) as conn:
            async with conn.execute("PRAGMA index_list('user')") as cur:
                indexes = {row[1] for row in await cur.fetchall()}
        assert "ix_user_email" in indexes, f"Unique email index dropped during DB migration: {indexes}"
        assert "ix_user_nickname" in indexes, f"Unique nickname index dropped during DB migration: {indexes}"

        # E2: User.mod(password=...) keeps both password and password_md5 consistent
        orig_pw_hash = user_mod.crypto.password_hash
        monkeypatch.setattr(user_mod.crypto, "password_hash", lambda w, salt=None, iterations=100: orig_pw_hash(w, salt=salt, iterations=100))
        await db.user.add("e@example.com", "old_pass_123", "127.0.0.1")
        u = await db.user.get(email="e@example.com", fields=("id",))
        uid = u["id"]

        await db.user.mod(uid, password="new_pass_456")
        assert await db.user.challenge("e@example.com", "new_pass_456") is True
        import hashlib
        new_md5 = hashlib.md5(b"new_pass_456").hexdigest()
        assert await db.user.challenge_md5("e@example.com", new_md5) is True

        # Conservation of encrypted Task env across update/read cycles
        tid = await db.tpl.add(
            uid,
            await db.user.encrypt(uid, {"har": 1}),
            await db.user.encrypt(uid, [{"req": "ok"}]),
            await db.user.encrypt(uid, ["ck"]),
            await db.user.encrypt(uid, {"ck": "v1"}),
        )
        task_payload = {"ck": "secret_cookie_val", "nested": [1, True, "中文"]}
        taskid = await db.task.add(tid, uid, await db.user.encrypt(uid, task_payload))
        row = await db.task.get(taskid, fields=("init_env",))
        assert await db.user.decrypt(uid, row["init_env"]) == task_payload
    finally:
        await engine.dispose()
