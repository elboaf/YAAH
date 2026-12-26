"""#1428 review: the fragment's freshness check runs OFF the event loop
and covers EVERY indexed file, HEAD moves, and new files - the sync
fragment_for_prompt stays an optimistic probe, the async twin (the path
the loop uses) is authoritative."""
import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.agent import workspace_map as wm
from backend.agent import config as config_mod

_KW = {"creationflags": 0x08000000} if sys.platform == "win32" else {}


def _git(ws: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(ws), *args], check=True,
                   capture_output=True, **_KW)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A clean git repo with a scheduler module (same shape as the
    main suite's fixture, minimal)."""
    ws = tmp_path / "repo"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "scheduler.py").write_text(
        "class Scheduler:\n    def run(self):\n        return 1\n",
        encoding="utf-8")
    (ws / "pkg" / "agent.py").write_text(
        "from pkg.scheduler import Scheduler\n\n\nclass Agent:\n"
        "    def __init__(self):\n        self.s = Scheduler()\n",
        encoding="utf-8")
    (ws / "notes.txt").write_text("not code\n", encoding="utf-8")
    _git(ws, "init", "-q", "-b", "master")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T", "add", "-A")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "-m", "init")
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    config_mod.save_config({"workspace_map": {"fragment_enabled": True}})
    return ws


def _cache(repo: Path) -> dict:
    return json.loads(
        wm.cache_path(str(repo)).read_text(encoding="utf-8"))


async def _until(predicate, timeout: float = 5.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.05)
        if predicate():
            return True
    return False


def test_full_freshness_probe_has_no_prefix_bound():
    """The sync probe checks EVERY indexed file, not a fixed prefix
    (the [:200] slice permanently excluded lower-ranked files)."""
    import inspect

    src = inspect.getsource(wm._cache_stale)
    assert "[:200]" not in src


@pytest.mark.asyncio
async def test_fragment_async_detects_head_move(repo):
    """A HEAD move is invisible to the mtime-only sync probe; the async
    twin's off-loop _needs_rebuild catches it and the scheduled refresh
    updates the cache."""
    await wm.get_map(str(repo))  # warm
    head_before = _cache(repo).get("head")
    assert head_before

    _git(ws := repo, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "--allow-empty", "-m", "head move")
    head_after = _git_head(ws)
    assert head_after != head_before

    frag = await wm.fragment_for_prompt_async(str(repo))
    assert frag  # stale-while-rebuild: serves the loaded bytes
    ok = await _until(lambda: _cache(repo).get("head") == head_after)
    assert ok, "the scheduled rebuild refreshed the cache HEAD"


def _git_head(ws: Path) -> str:
    out = subprocess.run(["git", "-C", str(ws), "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.mark.asyncio
async def test_fragment_async_warms_a_cold_cache_without_blocking(repo):
    """Cold cache: the async twin stays empty THIS turn but schedules
    the shared build (fragment-only usage warms the cache)."""
    wm._INFLIGHT.clear()
    path = wm.cache_path(str(repo))
    if path.exists():
        path.unlink()
    frag = await wm.fragment_for_prompt_async(str(repo))
    assert frag == ""
    ok = await _until(lambda: path.exists())
    assert ok, "cold fragment usage scheduled a warm build"


@pytest.mark.asyncio
async def test_fragment_async_detects_new_unindexed_file(repo):
    """A new source file the cache never indexed invalidates the cache -
    the sync mtime probe cannot see it (nothing to stat against)."""
    await wm.get_map(str(repo))  # warm
    (repo / "pkg" / "extra.py").write_text(
        "class Extra:\n    pass\n", encoding="utf-8")
    frag = await wm.fragment_for_prompt_async(str(repo))
    assert frag  # stale-while-rebuild still serves the loaded cache
    ok = await _until(
        lambda: "pkg/extra.py"
        in {f["path"] for f in _cache(repo).get("files", [])})
    assert ok, "the scheduled refresh indexed the new file"


def test_loop_awaits_the_async_fragment_helper():
    """The loop's per-turn append awaits the async twin (the authoritative
    freshness path), not the optimistic sync probe."""
    import inspect

    from backend.agent import loop as loop_mod

    src = inspect.getsource(loop_mod._run_agent_claimed)
    assert "await _workspace_map_fragment(workspace)" in src
