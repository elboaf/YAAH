"""#1399 - conversation delete must drop the two compaction registries.

`purge_conversation_state` (#1361) drops every per-conversation
in-process registry entry, but the compaction circuit breaker (#883)
and the last successful fold's token baseline (#884) were wired in
before the purge and never connected to it: both entries survived the
delete for the process lifetime, and a rowid-reused conversation
silently inherited the dead one's breaker state (an open breaker
suppresses the new conversation's fold attempts) and fold-token
baseline (the monotonic gate compares the next fold against the
inherited number).

Pinned behaviors:

  1. After `delete_conversation` + `purge_conversation_state`, the
     deleted conversation is gone from both `_compaction_breakers`
     and `_compaction_last_fold_tokens`.
  2. A fresh `_compaction_breaker_for` call for the (rowid-reused) id
     yields a fresh, unopened breaker - the dead conversation's
     opened breaker is not inherited.
"""

import pytest

from backend.agent import loop as loop_mod
from backend.agent import compaction as compaction_mod
from backend.db.database import create_conversation, delete_conversation


@pytest.fixture
def _clean_compaction_registries():
    """Both compaction registries start and end empty for the ids this
    suite touches (they are process-global)."""
    ids = range(1, 10000)

    def _purge_all():
        for cid in ids:
            loop_mod._compaction_breakers.pop(cid, None)
            loop_mod._compaction_last_fold_tokens.pop(cid, None)

    _purge_all()
    yield
    _purge_all()


async def test_purge_drops_compaction_registries_on_delete(_clean_compaction_registries):
    """Seed fold state for a conversation, delete it, purge: both
    registries must no longer carry the id (the #1361 purge's own
    docstring promises EVERY per-conversation entry)."""
    cid = await create_conversation("1399-folded", chat_type="chat")
    breaker = loop_mod._compaction_breaker_for(cid)
    for _ in range(breaker.min_failures_to_open):
        breaker.record_failure()
    assert breaker.is_open  # the inherited state would be an OPEN breaker
    loop_mod._compaction_last_fold_tokens[cid] = 18000

    assert await delete_conversation(cid)
    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    assert cid not in loop_mod._compaction_breakers
    assert cid not in loop_mod._compaction_last_fold_tokens

    # Rowid reuse: the same id later gets a FRESH breaker - the dead
    # conversation's opened one is not inherited, and no fold baseline
    # gates the next fold against the inherited number.
    fresh = loop_mod._compaction_breaker_for(cid)
    assert fresh is not breaker
    assert not fresh.is_open
    assert fresh.consecutive_failures == 0
    assert isinstance(fresh, compaction_mod.CircuitBreaker)
