"""Issue #258: existence probe for chat path links.

The frontend tokenizes path-shaped plain text in assistant messages and
probes each candidate via GET /api/files/exists. The endpoint must answer
False (never an error status) for paths that do not resolve to an existing
FILE. (#1450 dropped the containment gate: a path outside the workspace
is now linkable like any other - the probe only asks "is this a file?".)
"""
import pytest
from httpx import ASGITransport, AsyncClient

from backend.main import app


@pytest.mark.asyncio
async def test_file_exists_probe(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "x.txt").write_text("alpha\n")
    (tmp_path / "d").mkdir()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # An existing file inside the workspace -> True.
        r = await c.get(
            "/api/files/exists",
            params={"workspace": str(tmp_path), "path": "sub/x.txt"},
        )
        assert r.status_code == 200
        assert r.json() == {"exists": True}

        # A directory is not a linkable file.
        r = await c.get(
            "/api/files/exists",
            params={"workspace": str(tmp_path), "path": "sub"},
        )
        assert r.json() == {"exists": False}

        # A missing sibling renders as plain text in chat.
        r = await c.get(
            "/api/files/exists",
            params={"workspace": str(tmp_path), "path": "sub/nope.txt"},
        )
        assert r.json() == {"exists": False}

        # #1450: no containment gate - an existing file outside the
        # workspace answers True (still never an error status).
        outside = tmp_path.parent / ("outside-" + tmp_path.name + ".txt")
        outside.write_text("x")
        try:
            r = await c.get(
                "/api/files/exists",
                params={"workspace": str(tmp_path), "path": str(outside)},
            )
            assert r.status_code == 200
            assert r.json() == {"exists": True}
        finally:
            outside.unlink(missing_ok=True)

        # A missing path anywhere still answers False, not 400.
        for evil in (
            "../nope.txt",
            "sub/../../nope.txt",
            "/etc/definitely-not-here",
        ):
            r = await c.get(
                "/api/files/exists",
                params={"workspace": str(tmp_path), "path": evil},
            )
            assert r.status_code == 200
            assert r.json() == {"exists": False}


@pytest.mark.asyncio
async def test_file_exists_missing_workspace(tmp_path):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        # Missing relative target under a missing workspace: still False.
        r = await c.get(
            "/api/files/exists",
            params={"workspace": str(tmp_path / "gone"), "path": "x.txt"},
        )
        assert r.status_code == 200
        assert r.json() == {"exists": False}

        # #1450 review: an EXISTING absolute file is linkable even when the
        # workspace directory itself is missing.
        outside = tmp_path / "gone-outside.txt"
        outside.write_text("x")
        try:
            r = await c.get(
                "/api/files/exists",
                params={"workspace": str(tmp_path / "gone"), "path": str(outside)},
            )
            assert r.status_code == 200
            assert r.json() == {"exists": True}
        finally:
            outside.unlink(missing_ok=True)
