# Issue #1466: user-set chat rename via the sidebar's … menu. The backend
# half: PATCH /api/conversations/{id} accepts a title write (it always
# did), but the sidebar must not re-sort on a rename - a title-only PATCH
# is a cosmetic write and skips the updated_at bump (#1466 implementation
# note: update_conversation(..., touch_updated_at=False)).
#
# The frozen-title half (auto-title never overwrites a manual name) is
# covered by test_agent.py::test_title_skips_renamed_and_agent_chats and
# test_conversation_title.py::test_manual_titles_and_agent_chats_never_touched.

import pytest
from fastapi.testclient import TestClient


def _client():
    from backend.main import app

    return TestClient(app)


@pytest.mark.asyncio
async def test_patch_title_persists():
    """A title write through the endpoint lands on the conversation row."""
    with _client() as client:
        cid = client.post("/api/conversations", json={}).json()["id"]
        r = client.patch(f"/api/conversations/{cid}", json={"title": "Deploy notes"})
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True}
        conv = client.get(f"/api/conversations/{cid}").json()
        assert conv["title"] == "Deploy notes"


@pytest.mark.asyncio
async def test_title_only_patch_is_cosmetic_no_resort(monkeypatch):
    """#1466: the route must pass touch_updated_at=False for a title-only
    write so the sidebar list does not re-sort on a rename."""
    from backend import main as mainmod

    calls: list[dict] = []

    async def spy(conversation_id, **kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(mainmod, "update_conversation", spy)
    with _client() as client:
        cid = client.post("/api/conversations", json={}).json()["id"]
        r = client.patch(f"/api/conversations/{cid}", json={"title": "Renamed"})
        assert r.status_code == 200, r.text
    assert calls and calls[0].get("touch_updated_at") is False
    assert calls[0].get("title") == "Renamed"


@pytest.mark.asyncio
async def test_non_title_patch_still_touches(monkeypatch):
    """The cosmetic rule is scoped to title-ONLY writes: a workspace (or
    any mixed) PATCH keeps the default updated_at bump."""
    from backend import main as mainmod

    calls: list[dict] = []

    async def spy(conversation_id, **kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(mainmod, "update_conversation", spy)
    with _client() as client:
        cid = client.post("/api/conversations", json={}).json()["id"]
        r = client.patch(f"/api/conversations/{cid}", json={"workspace": "C:/somewhere"})
        assert r.status_code == 200, r.text
        r = client.patch(
            f"/api/conversations/{cid}", json={"title": "T", "workspace": "C:/x"}
        )
        assert r.status_code == 200, r.text
    assert len(calls) == 2
    assert calls[0].get("touch_updated_at") is True
    assert "touch_updated_at" not in calls[0] or calls[0]["touch_updated_at"] is True
    assert calls[1].get("touch_updated_at") is True


@pytest.mark.asyncio
async def test_rename_does_not_change_updated_at_end_to_end():
    """The real write path: a cosmetic title PATCH leaves updated_at
    untouched while the title itself persists (the no-resort invariant,
    verified against the database rather than a spy)."""
    with _client() as client:
        cid = client.post("/api/conversations", json={}).json()["id"]
        # #1466 review: seed a fixed PAST timestamp - creation and PATCH can
        # land within the same SQLite second, and datetime('now')'s second
        # resolution would let a wrong touch pass the comparison below
        # vacuously. A seeded past value makes any bump visible.
        from backend.db.database import open_db

        async with open_db() as db:
            await db.execute(
                "UPDATE conversations SET updated_at = '2020-01-01 00:00:00'"
                " WHERE id = ?",
                (cid,),
            )
            await db.commit()
        r = client.patch(f"/api/conversations/{cid}", json={"title": "Frozen name"})
        assert r.status_code == 200, r.text
        conv = client.get(f"/api/conversations/{cid}").json()
        assert conv["title"] == "Frozen name"
        assert conv["updated_at"] == "2020-01-01 00:00:00"