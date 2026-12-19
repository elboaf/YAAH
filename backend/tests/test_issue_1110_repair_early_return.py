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


@pytest.mark.asyncio
async def test_unread_catalog_defers_ambiguous_rows(monkeypatch):
    """#1257 review (major): a listing error is not a "does not host"
    answer. A bare row that the ERRORING provider's catalog could not be
    read for stays bare (next boot retries) instead of being committed to
    the wrong provider - a qualified pin is never rewritten later. A row
    whose host is unambiguous among the READABLE catalogs still repairs."""
    _write_config(
        {
            "groq": {"api_base": "http://groq.test", "api_key": "k", "model": "m1"},
            "old": {"api_base": "http://old.test", "api_key": "k", "model": "m2"},
        },
        active_provider="groq",
    )
    async with db_mod.open_db() as db:
        await db.execute(
            "UPDATE conversations SET model = '', subagent_model = ''"
        )
        await db.execute("UPDATE agents SET model = '', subagent_model = ''")
        await db.commit()
    # Insert this test's OWN rows (the shared DB may carry earlier
    # tests' rows; ordering across tests must not leak in).
    async with db_mod.open_db() as db:
        await db.execute(
            "INSERT INTO conversations (model) VALUES (?), (?)",
            ("old-model", "groq-model"),
        )
        await db.commit()

    catalogs = {
        "providers": {
            "groq": {"models": ["groq-model"], "error": None},
            # The self-signed legacy-grant shape: TLS failure, no models.
            "old": {"models": [], "error": "TLS certificate verification failed"},
        }
    }

    async def fake_list_all_models(providers):
        return catalogs

    monkeypatch.setattr(
        "backend.agent.providers.list_all_models", fake_list_all_models
    )
    result = await repair_bare_model_scopes()
    assert result["repaired"] == 1
    assert result["deferred"] == 1
    assert result["unread"] == ["old"]
    async with db_mod.open_db() as db:
        cur = await db.execute(
            "SELECT model FROM conversations WHERE model != ''"
            " AND model NOT LIKE '%::%'"
        )
        bare = [r["model"] for r in await cur.fetchall()]
        cur = await db.execute(
            "SELECT model FROM conversations WHERE model LIKE 'groq::%'"
        )
        qualified = [r["model"] for r in await cur.fetchall()]
    # The deferrable row stayed BARE; the unambiguous one qualified.
    assert "old-model" in bare
    assert "groq::groq-model" in qualified


@pytest.mark.asyncio
async def test_deferral_retries_on_a_later_boot(monkeypatch):
    """The deferred row is not stranded: when the provider becomes
    readable, the next repair pass qualifies it."""
    _write_config(
        {"old": {"api_base": "http://old.test", "api_key": "k", "model": "m2"}},
        active_provider="old",
    )
    async with db_mod.open_db() as db:
        await db.execute(
            "UPDATE conversations SET model = '', subagent_model = ''"
        )
        await db.execute("UPDATE agents SET model = '', subagent_model = ''")
        await db.commit()
    await _insert_bare_conversation("old-model")

    state = {"readable": False}
    catalogs = {
        "providers": {
            "old": lambda: {
                "models": ["old-model"] if state["readable"] else [],
                "error": None if state["readable"] else "TLS cert failed",
            },
        }
    }

    async def fake_list_all_models(providers):
        return {"providers": {
            n: pm() if callable(pm) else pm for n, pm in catalogs["providers"].items()
        }}

    monkeypatch.setattr(
        "backend.agent.providers.list_all_models", fake_list_all_models
    )
    # Boot 1: unread -> deferred.
    r1 = await repair_bare_model_scopes()
    assert r1["repaired"] == 0 and r1["deferred"] == 1
    # Boot 2: the flag is per-process; reset it the way a restart does.
    db_mod._repair_scope_done = False
    state["readable"] = True
    r2 = await repair_bare_model_scopes()
    assert r2["repaired"] == 1
    async with db_mod.open_db() as db:
        cur = await db.execute(
            "SELECT model FROM conversations WHERE model != ''"
        )
        rows = [r["model"] for r in await cur.fetchall()]
    assert rows == ["old::old-model"]
