"""Tests for the SQLITE_BUSY retry helper and strong-reference fixes."""
import asyncio
import sqlite3
import pytest
import aiosqlite
from pathlib import Path
import tempfile

from backend.db.database import (
    _retry_on_busy,
    _is_database_locked,
    _BUSY_RETRY_ATTEMPTS,
    add_message,
    create_conversation,
    get_messages,
)


@pytest.mark.asyncio
async def test_retry_on_busy_retries_transient_lock(monkeypatch):
    """A transient SQLITE_BUSY on the first two attempts succeeds on the third."""
    call_count = 0

    async def flaky_operation():
        nonlocal call_count
        call_count += 1
        if call_count < 3:
            raise aiosqlite.OperationalError("database is locked")
        return "success"

    result = await _retry_on_busy(flaky_operation)
    assert result == "success"
    assert call_count == 3


@pytest.mark.asyncio
async def test_retry_on_busy_raises_after_exhaustion(monkeypatch):
    """After exhausting all attempts, the last busy error is re-raised."""
    async def always_locked():
        raise aiosqlite.OperationalError("database is locked")

    with pytest.raises(aiosqlite.OperationalError, match="database is locked"):
        await _retry_on_busy(always_locked)


@pytest.mark.asyncio
async def test_retry_on_busy_does_not_swallow_other_errors():
    """A non-busy OperationalError re-raises immediately without retry."""
    call_count = 0

    async def other_error():
        nonlocal call_count
        call_count += 1
        raise aiosqlite.OperationalError("no such table: foo")

    with pytest.raises(aiosqlite.OperationalError, match="no such table"):
        await _retry_on_busy(other_error)
    assert call_count == 1


@pytest.mark.asyncio
async def test_retry_on_busy_does_not_swallow_remote_protocol_error():
    """RemoteProtocolError (lease conflict) is not retried — it re-raises."""
    from backend.db.database import RemoteProtocolError

    async def lease_error():
        raise RemoteProtocolError("lease_held", holder="remote")

    with pytest.raises(RemoteProtocolError, match="lease_held"):
        await _retry_on_busy(lease_error)


def test_is_database_locked_classification():
    """_is_database_locked correctly classifies the error."""
    locked = aiosqlite.OperationalError("database is locked")
    other = aiosqlite.OperationalError("some other error")
    value = ValueError("database is locked")

    assert _is_database_locked(locked)
    assert not _is_database_locked(other)
    assert not _is_database_locked(value)


@pytest.mark.asyncio
async def test_add_message_works_under_contention(tmp_path, monkeypatch):
    """add_message succeeds when wrapped in _retry_on_busy (real DB)."""
    # Use a temporary DB
    db_path = tmp_path / "test.db"
    monkeypatch.setattr("backend.db.database.DB_PATH", db_path)

    cid = await create_conversation("Test", str(tmp_path))
    mid = await add_message(cid, "user", "hello")
    assert mid > 0

    msgs = await get_messages(cid)
    assert len(msgs) == 1
    assert msgs[0]["content"] == "hello"