"""Issue #1110: the lifespan repair makes NO provider HTTP call when there
is nothing to repair.

The old order did list_all_models() (GET /models per provider, 4 s timeout
each, plus a /props probe) BEFORE looking at the database, so an offline
provider held the start of the server for seconds even on a database that
was already repaired. The fix scans the four scope columns first and
returns at once when no bare model id exists.

Two slices, matching the acceptance list:
  1. no bare rows  -> zero HTTP calls, result {"repaired": 0, "found": 0}
  2. a bare row    -> the full repair still runs (unchanged behavior)
"""
import json

import pytest

from backend.db import database as db_mod
from backend.db.database import repair_bare_model_scopes
from backend.agent import config as config_mod


def _write_config(providers: dict, active_provider: str = "groq"):
    config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    config_mod.CONFIG_PATH.write_text(
        json.dumps(
            {
                "access_mode": "full",
                "providers": providers,
                "active_provider": active_provider,
            }
        ),
        encoding="utf-8",
    )


def _boom(*args, **kwargs):
    raise AssertionError(
        "list_all_models must not be called when no bare model id exists"
    )


@pytest.fixture(autouse=True)
def _fresh_flag():
    db_mod._repair_scope_done = False
    yield
    db_mod._repair_scope_done = False
    if config_mod.CONFIG_PATH.exists():
        config_mod.CONFIG_PATH.unlink()


async def _insert_bare_conversation(value: str):
    async with db_mod.open_db() as db:
        await db.execute(
            "INSERT INTO conversations (model) VALUES (?)", (value,)
        )
        await db.commit()


@pytest.mark.asyncio
async def test_no_bare_rows_makes_no_http_call(monkeypatch):
    """Acceptance: on a database with no bare model ids the repair makes
    no HTTP call before it returns."""
    _write_config(
        {
            "groq": {
                "api_base": "http://groq.test",
                "api_key": "k-groq",
                "model": "llama-3.3-70b",
            }
        }
    )
    # Make sure the DB starts clean: qualified/empty values only.
    async with db_mod.open_db() as db:
        await db.execute(
            "UPDATE conversations SET model = '', subagent_model = ''"
        )
        await db.execute("UPDATE agents SET model = '', subagent_model = ''")
        await db.commit()

    monkeypatch.setattr(
        "backend.agent.providers.list_all_models", _boom, raising=False
    )
    result = await repair_bare_model_scopes()
    assert result == {"repaired": 0, "found": 0}
    assert db_mod._repair_scope_done is True


@pytest.mark.asyncio
async def test_bare_rows_still_repair(monkeypatch):
    """Acceptance: on a database WITH bare ids the repair result is the
    same as before the early-return scan."""
    _write_config(
        {
            "groq": {
                "api_base": "http://groq.test",
                "api_key": "k-groq",
                "model": "llama-3.3-70b",
            },
            "openai": {
                "api_base": "http://openai.test",
                "api_key": "k-openai",
                "model": "gpt-5.2",
            },
        }
    )
    async with db_mod.open_db() as db:
        await db.execute(
            "UPDATE conversations SET model = '', subagent_model = ''"
        )
        await db.execute("UPDATE agents SET model = '', subagent_model = ''")
        await db.commit()
    await _insert_bare_conversation("llama-3.3-70b")

    catalogs = {
        "providers": {
            "groq": {"models": ["llama-3.3-70b"], "error": None},
            "openai": {"models": [], "error": None},
        }
    }

    async def fake_list_all_models(providers):
        return catalogs

    monkeypatch.setattr(
        "backend.agent.providers.list_all_models", fake_list_all_models
    )
    result = await repair_bare_model_scopes()
    assert result["repaired"] == 1
    assert result["found"] == 1
    async with db_mod.open_db() as db:
        cur = await db.execute(
            "SELECT model FROM conversations WHERE model LIKE '%::%'"
        )
        rows = await cur.fetchall()
    assert [r["model"] for r in rows] == ["groq::llama-3.3-70b"]
