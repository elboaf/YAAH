"""Issue #1472: rename a workspace — a custom display label per workspace row.

Acceptance criteria (from the issue's spec + validation note):

  1. PATCH /api/workspaces/{workspace_id} sets label; empty/null resets to
     basename; 404 on unknown id; 400 on >64 chars or whitespace-only non-empty;
     local-only (no remote proxy).
  2. Upsert/seed paths do not clobber an existing custom label.
  3. Sidebar: pencil on local, non-Default rows; inline input; Enter saves,
     Esc cancels; trim; reject empty; 64-char cap.

Shape: real DB + real app via AsyncClient (the test_issue_1109 pattern).
"""

import pytest
from httpx import ASGITransport, AsyncClient

from backend.db.database import (
    open_db,
    upsert_workspace,
    set_workspace_label,
)


@pytest.fixture(autouse=True)
async def _clean_workspaces():
    """Clear the workspaces table before each test."""
    async with open_db() as db:
        await db.execute("DELETE FROM workspaces")
        await db.execute(
            "INSERT INTO workspaces (path, label, last_opened_at) "
            "VALUES (NULL, 'Default', datetime('now'))"
        )
        await db.commit()
    yield


async def _seed_workspace(path: str, label: str | None = None) -> int:
    """Insert a workspace row and return its id."""
    async with open_db() as db:
        cur = await db.execute(
            "INSERT INTO workspaces (path, label, last_opened_at) "
            "VALUES (?, COALESCE(?, ''), datetime('now'))",
            (path, label),
        )
        await db.commit()
        return cur.lastrowid


# ---- set_workspace_label (database layer) ----


async def test_set_label_updates_the_row():
    wid = await _seed_workspace("C:\\projects\\alpha")
    result = await set_workspace_label(wid, "My Alpha")
    assert result == {"id": wid, "label": "My Alpha"}
    async with open_db() as db:
        cur = await db.execute("SELECT label FROM workspaces WHERE id = ?", (wid,))
        row = await cur.fetchone()
        assert row["label"] == "My Alpha"


async def test_set_label_empty_resets_to_basename():
    wid = await _seed_workspace("C:\\projects\\alpha", "Custom Name")
    result = await set_workspace_label(wid, "")
    assert result["label"] == "alpha"


async def test_set_label_none_resets_to_basename():
    wid = await _seed_workspace("C:\\projects\\alpha", "Custom Name")
    result = await set_workspace_label(wid, None)
    assert result["label"] == "alpha"


async def test_set_label_trims_whitespace():
    wid = await _seed_workspace("C:\\projects\\alpha")
    result = await set_workspace_label(wid, "  My Label  ")
    assert result["label"] == "My Label"


async def test_set_label_unknown_id_raises_keyerror():
    with pytest.raises(KeyError):
        await set_workspace_label(99999, "Nope")


async def test_set_label_default_raises_valueerror():
    async with open_db() as db:
        cur = await db.execute("SELECT id FROM workspaces WHERE path IS NULL")
        row = await cur.fetchone()
        default_id = row["id"]
    with pytest.raises(ValueError):
        await set_workspace_label(default_id, "Nope")


# ---- PATCH /api/workspaces/{workspace_id} (route layer) ----


async def test_patch_route_sets_label():
    wid = await _seed_workspace("C:\\projects\\beta")
    async with AsyncClient(transport=ASGITransport(app=__import__("backend.main", fromlist=["app"]).app),
                           base_url="http://testserver") as c:
        res = await c.patch(f"/api/workspaces/{wid}", json={"label": "Beta Label"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["label"] == "Beta Label"


async def test_patch_route_empty_resets_to_basename():
    wid = await _seed_workspace("C:\\projects\\gamma", "Custom")
    async with AsyncClient(transport=ASGITransport(app=__import__("backend.main", fromlist=["app"]).app),
                           base_url="http://testserver") as c:
        res = await c.patch(f"/api/workspaces/{wid}", json={"label": ""})
    assert res.status_code == 200
    assert res.json()["label"] == "gamma"


async def test_patch_route_null_resets_to_basename():
    wid = await _seed_workspace("C:\\projects\\delta", "Custom")
    async with AsyncClient(transport=ASGITransport(app=__import__("backend.main", fromlist=["app"]).app),
                           base_url="http://testserver") as c:
        res = await c.patch(f"/api/workspaces/{wid}", json={"label": None})
    assert res.status_code == 200
    assert res.json()["label"] == "delta"


async def test_patch_route_404_on_unknown_id():
    async with AsyncClient(transport=ASGITransport(app=__import__("backend.main", fromlist=["app"]).app),
                           base_url="http://testserver") as c:
        res = await c.patch("/api/workspaces/99999", json={"label": "Nope"})
    assert res.status_code == 404


async def test_patch_route_400_on_too_long():
    wid = await _seed_workspace("C:\\projects\\epsilon")
    async with AsyncClient(transport=ASGITransport(app=__import__("backend.main", fromlist=["app"]).app),
                           base_url="http://testserver") as c:
        res = await c.patch(f"/api/workspaces/{wid}", json={"label": "x" * 65})
    assert res.status_code == 400


async def test_patch_route_400_on_default():
    async with open_db() as db:
        cur = await db.execute("SELECT id FROM workspaces WHERE path IS NULL")
        row = await cur.fetchone()
        default_id = row["id"]
    async with AsyncClient(transport=ASGITransport(app=__import__("backend.main", fromlist=["app"]).app),
                           base_url="http://testserver") as c:
        res = await c.patch(f"/api/workspaces/{default_id}", json={"label": "Nope"})
    assert res.status_code == 400


# ---- upsert/seed paths do not clobber custom labels ----


async def test_upsert_does_not_clobber_custom_label():
    """upsert_workspace on an existing path touches last_opened_at but does
    not overwrite a custom label."""
    wid = await _seed_workspace("C:\\projects\\zeta", "My Custom Label")
    await upsert_workspace("C:\\projects\\zeta")
    async with open_db() as db:
        cur = await db.execute("SELECT label FROM workspaces WHERE id = ?", (wid,))
        row = await cur.fetchone()
        assert row["label"] == "My Custom Label"