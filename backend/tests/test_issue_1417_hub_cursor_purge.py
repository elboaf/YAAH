"""#1417 - the hub tape cursor must not survive a conversation purge.

`purge_conversation_state` (#1361) drops every per-conversation
in-process registry so a reused rowid cannot resurrect stale state -
but the hub's tape cursor (`hub._tape_seqs`, written by every tape
append via `scheduler._tape_append -> hub.note_tape_seq`) was added
after the purge work (#1182 review round 10) and never wired into it.
`note_tape_seq` is a one-way ratchet, so the leaked entry is permanent
for the process lifetime and a rowid-reused conversation would inherit
the dead conversation's baseline.

Pinned behaviors (the validation note's acceptance criteria):

  1. after `delete_conversation` + `purge_conversation_state`, the
     conversation's hub cursor is gone (`hub.tape_cursor(cid) == 0`);
  2. a subsequent `note_tape_seq(cid, n)` lands (no ratchet - the
     fresh conversation's first append is not swallowed);
  3. the drop respects `_hub_key` normalization (#1203): an
     owner-qualified remote key is dropped by its qualified form.
"""

import pytest

from backend.agent import hub as hub_mod
from backend.agent import loop as loop_mod
from backend.db.database import create_conversation, delete_conversation


@pytest.fixture
def _clean_cursor():
    """The hub cursor map is process-global: start and end empty for
    the ids this suite touches (the same blind spot #1417 names in the
    #1361 fixture)."""
    ids = range(1, 10000)

    def _purge_all():
        for cid in ids:
            hub_mod.purge_conversation(cid)
            # #1432: this suite drives purge_conversation_state with
            # cancel_live_run=True, so cancel_agent's last-resort branch
            # leaves a pre-admission stop marker on the cid. The cursor
            # fixture must sweep it too - a marker with no run to consume
            # it leaks into every later test in the worker.
            loop_mod._pre_admission_stops.discard(cid)
            loop_mod._cancel_events.pop(cid, None)

    _purge_all()
    yield
    _purge_all()


async def test_delete_purges_the_hub_tape_cursor(_clean_cursor):
    """Criteria 1 + 2: the cursor is dropped by the purge, and the next
    append lands on a clean baseline."""
    cid = await create_conversation("1417-cursor-purge")

    # Every settled run leaves the last append's cursor behind.
    hub_mod.note_tape_seq(cid, 42)
    assert hub_mod.tape_cursor(cid) == 42

    # The delete route: row gone, full purge runs.
    assert await delete_conversation(cid) is True
    loop_mod.purge_conversation_state(cid, cancel_live_run=True)

    # The cursor entry is GONE (pre-fix it survived the purge).
    assert hub_mod.tape_cursor(cid) == 0

    # And the ratchet is dead: a fresh conversation reusing this id can
    # record its own first cursor (pre-fix, any value <= 42 was ignored).
    hub_mod.note_tape_seq(cid, 1)
    assert hub_mod.tape_cursor(cid) == 1


async def test_purge_drops_the_qualified_remote_key(_clean_cursor):
    """Criterion 3: the drop goes through `_hub_key`, so an
    owner-qualified remote cursor is purged by its qualified form."""
    key = hub_mod.remote_hub_key("owner-1", "conv-9")
    hub_mod.note_tape_seq(key, 7)
    assert hub_mod.tape_cursor(key) == 7

    hub_mod.purge_conversation(key)
    assert hub_mod.tape_cursor(key) == 0
