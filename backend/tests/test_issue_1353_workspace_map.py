"""Issue #1353: the workspace map — tool, cache, ranking, fallback,
fragment, parity.

Acceptance criteria pinned here:
1. ranked definitions with signatures for a name pattern, within budget,
   fast warm / bounded cold;
2. "where is X defined and who calls it" answered from the map;
3. dirty flags on uncommitted files, none on a clean checkout;
4. a zero-supported-language workspace returns the coarse fallback, never
   an error;
5. the fragment stays under its cap, measured through the manifest;
6. two concurrent callers share one cache, one rebuild per workspace;
7. the tool is registered for chats, sub-agents, and scheduled fires.
"""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from backend.agent import workspace_map as wm


# ---------------------------------------------------------------- fixtures

def _git(ws: Path, *args: str) -> None:
    kwargs = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    subprocess.run(
        ["git", "-C", str(ws), *args], check=True,
        capture_output=True, **kwargs,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A small clean Python repo with a known symbol layout."""
    ws = tmp_path / "repo"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "scheduler.py").write_text(
        "class Scheduler:\n"
        "    def run(self):\n"
        "        return 1\n"
        "\n"
        "\n"
        "def make_scheduler(name):\n"
        "    return Scheduler()\n",
        encoding="utf-8",
    )
    (ws / "pkg" / "agent.py").write_text(
        "from pkg.scheduler import Scheduler\n"
        "\n"
        "\n"
        "class Agent:\n"
        "    def __init__(self):\n"
        "        self.scheduler = Scheduler()\n"
        "\n"
        "\n"
        "def run_agent():\n"
        "    return Agent()\n",
        encoding="utf-8",
    )
    (ws / "notes.txt").write_text("not code\n", encoding="utf-8")
    _git(ws, "init", "-q", "-b", "master")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "add", "-A")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "-m", "init")
    # Redirect the cache to the throwaway tmp dir (never backend/data).
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    return ws


@pytest.fixture
def noncode(tmp_path, monkeypatch):
    """A workspace with zero supported languages (#820 any-workspace)."""
    ws = tmp_path / "plain"
    ws.mkdir()
    (ws / "README.txt").write_text("just text\n", encoding="utf-8")
    (ws / "data.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    return ws


# ------------------------------------------------------- AC1: ranked map

@pytest.mark.asyncio
async def test_tool_returns_ranked_signatures_within_budget(repo):
    result = await wm.workspace_map(str(repo), pattern="scheduler",
                                    budget=1500)
    assert "error" not in result
    paths = [f["path"] for f in result["files"]]
    assert any("scheduler.py" in p for p in paths)
    # signature content present
    joined = json.dumps(result)
    assert "Scheduler" in joined
    assert "make_scheduler" in joined
    # budget respected (rough char-based estimate, generous slack)
    assert len(joined) // wm._CHARS_PER_TOKEN <= 1500 * 2


@pytest.mark.asyncio
async def test_tool_never_raises_on_pattern_error(repo):
    result = await wm.workspace_map(str(repo), pattern="[[[", budget=500)
    # fnmatch/substring matching tolerates junk patterns; no raise, no error
    assert "error" not in result or isinstance(result.get("error"), str)


@pytest.mark.asyncio
async def test_warm_call_is_fast(repo):
    await wm.get_map(str(repo))  # cold build
    import time

    t0 = time.time()
    await wm.get_map(str(repo))  # warm
    assert time.time() - t0 < 2.0


# ------------------------------------------- AC2: one call, one read

@pytest.mark.asyncio
async def test_map_answers_definition_and_callers(repo):
    result = await wm.workspace_map(str(repo), pattern="Scheduler")
    paths = {f["path"] for f in result["files"]}
    # definition site and a caller both surface from ONE tool call
    assert any("scheduler.py" in p for p in paths)
    assert any("agent.py" in p for p in paths)


# --------------------------------------------------- AC3: dirty flags

@pytest.mark.asyncio
async def test_clean_checkout_has_no_dirty_flags(repo):
    await wm.get_map(str(repo))
    result = await wm.workspace_map(str(repo), pattern="")
    assert result["files"]
    assert not any(f["dirty"] for f in result["files"])


@pytest.mark.asyncio
async def test_uncommitted_file_flagged_dirty(repo):
    (repo / "pkg" / "scheduler.py").write_text(
        "# edited\n\nclass Scheduler:\n    pass\n", encoding="utf-8"
    )
    wm._INFLIGHT.clear()
    await wm.get_map(str(repo), rebuild=True)
    result = await wm.workspace_map(str(repo), pattern="scheduler")
    dirty = [f["path"] for f in result["files"] if f["dirty"]]
    assert any("scheduler.py" in p for p in dirty)


@pytest.mark.asyncio
async def test_untracked_directory_file_flagged_dirty(repo):
    """#1428 review: default porcelain collapses an untracked directory
    to one "?? newpkg/" entry; --untracked-files=all names the file
    itself so the membership check flags it."""
    (repo / "newpkg").mkdir()
    (repo / "newpkg" / "fresh.py").write_text(
        "def fresh():\n    return 1\n", encoding="utf-8"
    )
    wm._INFLIGHT.clear()
    wm._DIRTY_CACHE.clear()
    await wm.get_map(str(repo), rebuild=True)
    result = await wm.workspace_map(str(repo), pattern="fresh")
    dirty = [f["path"] for f in result["files"] if f["dirty"]]
    assert "newpkg/fresh.py" in dirty


@pytest.mark.asyncio
async def test_subdirectory_workspace_dirty_paths_convert(repo):
    """#1428 review: a workspace rooted at a SUBDIRECTORY (repo/pkg)
    stores map paths relative to itself ("normal.py"), but git porcelain
    reports toplevel-relative paths ("pkg/normal.py") - the dirty flags
    must survive the coordinate conversion."""
    sub = repo / "pkg"
    (sub / "normal.py").write_text(
        "class Scheduler:\n    pass\n\n# edited\n", encoding="utf-8"
    )
    wm._INFLIGHT.clear()
    wm._DIRTY_CACHE.clear()
    await wm.get_map(str(sub), rebuild=True)
    result = await wm.workspace_map(str(sub), pattern="")
    by_path = {f["path"]: f for f in result["files"]}
    assert "normal.py" in by_path  # workspace-relative keying
    assert by_path["normal.py"]["dirty"] is True


@pytest.mark.asyncio
async def test_dirty_cache_survives_warm_requests(repo, monkeypatch):
    """#1428 review: the dirty cache must live across requests (a fresh
    map dict is loaded from disk each warm call), so sequential warm
    calls run git status at most once per the configured interval."""
    # Count GIT RUNS, not wrapper invocations: the cache lives inside
    # the real function, so the wrapper fires on every request while a
    # cache hit skips the subprocess. subprocess.run is the seam.
    import subprocess as _sp

    runs = []
    real_run = _sp.run

    def _counting_run(cmd, *a, **k):
        if isinstance(cmd, list) and "status" in cmd:
            runs.append(cmd)
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(_sp, "run", _counting_run)
    wm._DIRTY_CACHE.clear()
    await wm.workspace_map(str(repo), pattern="")
    await wm.workspace_map(str(repo), pattern="")
    assert len(runs) == 1


@pytest.mark.asyncio
async def test_glob_pattern_matches_symbol_names(repo):
    """#1428 review: the schema advertises name patterns for symbols
    too ('Scheduler*') '+\n    a glob must hit the definition file, not fall through
    to a literal substring search."""
    result = await wm.workspace_map(str(repo), pattern="Sched*")
    paths = {f["path"] for f in result["files"]}
    assert any("scheduler.py" in p for p in paths)


@pytest.mark.asyncio
async def test_matching_symbol_survives_the_signature_cap(repo):
    """#1428 review: a file with more symbols than the per-file cap
    still surfaces the MATCHING definition first '+\n    the cap no longer drops it in favour of the rest."""
    syms = []
    for i in range(15):
        syms.append(f"def plain_{i}():\n    return {i}\n")
    syms.append("def needle_target():\n    return 1\n")
    (repo / "pkg" / "many.py").write_text(
        chr(10).join(syms), encoding="utf-8"
    )
    wm._INFLIGHT.clear()
    await wm.get_map(str(repo), rebuild=True)
    result = await wm.workspace_map(str(repo), pattern="needle_target")
    entry = next(f for f in result["files"] if "many.py" in f["path"])
    assert entry["signatures"][0].startswith("def needle_target")


@pytest.mark.asyncio
async def test_tiny_budget_does_not_pass_the_first_file_free(repo):
    """#1428 review: the budget binds the FIRST entry too
    an oversized first file no longer rides in untouched."""
    await wm.get_map(str(repo), rebuild=True)
    result = await wm.workspace_map(str(repo), pattern="", budget=200)
    total_sig_chars = sum(
        len(s)
        for f in result["files"]
        for s in f["signatures"]
    )
    # 200 tokens ~ 800 chars: signatures + block + envelope must stay
    # within a bound the old code (480+ chars before metadata) blew.
    assert total_sig_chars <= 800


# --------------------------------------- AC4: fallback, never an error

@pytest.mark.asyncio
async def test_noncode_workspace_gets_coarse_map(noncode):
    result = await wm.workspace_map(str(noncode), pattern="")
    assert "error" not in result
    # #1428 review: the non-code workspace gets the coarse fallback in
    # the SAME shape as the cold empty-flag fallback - a no-symbol-data
    # info plus the actual file listing (README.txt, data.json), not a
    # bare info and never a misleading empty file list. The answer must
    # stay distinguishable from a genuinely empty folder.
    assert "info" in result
    assert "no symbol data" in result["info"]
    assert "README.txt" in result.get("files", [])
    assert "data.json" in result.get("files", [])


@pytest.mark.asyncio
async def test_genuinely_empty_folder_answer_differs(tmp_path, monkeypatch):
    ws = tmp_path / "bare"
    ws.mkdir()
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    result = await wm.workspace_map(str(ws), pattern="")
    assert "error" not in result
    # either the empty-flag coarse fallback or the renderer's empty-folder
    # info; never a non-code answer claiming unsupported-language files.
    if "info" in result:
        assert "workspace is empty" in result["info"]


@pytest.mark.asyncio
async def test_dotfile_only_workspace_is_not_empty(tmp_path, monkeypatch):
    """#1428 review: a workspace holding only dotfiles (just .env) is
    not genuinely empty - it must not get the "workspace is empty"
    verdict. The listing skips dotfiles, so the answer is the honest
    hidden-or-unsupported info, distinct from both other answers."""
    ws = tmp_path / "dotfiles"
    ws.mkdir()
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    result = await wm.workspace_map(str(ws), pattern="")
    assert "error" not in result
    assert "info" in result
    assert "workspace is empty" not in result["info"]
    assert ".env" not in (result.get("files") or [])


@pytest.mark.asyncio
async def test_empty_workspace_never_errors(tmp_path, monkeypatch):
    ws = tmp_path / "empty"
    ws.mkdir()
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    result = await wm.workspace_map(str(ws), pattern="")
    assert "error" not in result


# ------------------------------------------------ AC5: fragment cap

def test_fragment_off_by_default(repo):
    assert wm.fragment_enabled() is False
    assert wm.fragment_for_prompt(str(repo)) == ""


def test_fragment_under_cap_when_enabled(repo, monkeypatch):
    from backend.agent import config as config_mod

    config_mod.save_config({"workspace_map": {"fragment_enabled": True}})
    asyncio.run(wm.get_map(str(repo)))
    frag = wm.fragment_for_prompt(str(repo))
    assert frag
    assert len(frag.encode("utf-8")) <= wm.FRAGMENT_TOKEN_CAP * wm._CHARS_PER_TOKEN


def test_fragment_never_rides_the_frozen_head(repo, monkeypatch):
    """#1428 review: the fragment must NOT be appended to the system prompt
    head (persisted as frozen_system_prompt). The loop builds it per turn
    and rides a TAIL message instead; this pins the contract the loop
    relies on - a head append would make the fragment durable conversation
    state (flag off / cache deleted / backend restart would still replay
    the bytes)."""
    import inspect

    from backend.agent import loop as loop_mod

    src = inspect.getsource(loop_mod._run_agent_claimed)
    # The fragment helper is called, and its result is appended to
    # `messages` (the tail slot) - never interpolated into system_prompt.
    call = src.find("_workspace_map_fragment(workspace)")
    assert call != -1
    around = src[call:call + 400]
    assert 'messages.append({"role": "user", "content": map_fragment})' in around
    assert "system_prompt" not in around


@pytest.mark.asyncio
async def test_stale_cache_served_while_rebuild_runs(repo):
    """#1428 review: a stale cache is served IMMEDIATELY while the
    shared in-flight task refreshes it in the background \n    the caller does not wait for the rebuild (the docstring's own
    contract)."""
    await wm.get_map(str(repo))  # warm
    (repo / "pkg" / "scheduler.py").write_text(
        "class Scheduler:\n\n\n# edited\n", encoding="utf-8"
    )
    import time

    t0 = time.time()
    cache, rebuilt = await wm.get_map(str(repo))
    elapsed = time.time() - t0
    assert rebuilt is False  # stale served, rebuild runs in background
    assert cache.get("files")  # real bytes, not the empty fallback
    assert elapsed < 1.0


# ------------------------------------- AC6: concurrent callers, one build

@pytest.mark.asyncio
async def test_concurrent_callers_share_one_build(repo):
    calls = []
    orig = wm._rebuild_sync

    def counting(root, path=None):
        calls.append(1)
        return orig(root, path)

    wm._rebuild_sync = counting
    try:
        results = await asyncio.gather(
            wm.get_map(str(repo)),
            wm.get_map(str(repo)),
            wm.get_map(str(repo)),
        )
    finally:
        wm._rebuild_sync = orig
    assert len(results) == 3
    assert all("files" in m for m, _ in results)
    # one rebuild for the workspace, not three
    assert len(calls) == 1


# --------------------------------------------- AC7: registration parity

def test_tool_registered_everywhere():
    from backend.agent import tools as tools_mod

    assert "workspace_map" in tools_mod.EXECUTORS
    names = {s["function"]["name"] for s in tools_mod.TOOLS_SCHEMA}
    assert "workspace_map" in names
    # offered on every host and every surface (chats, sub-agents, fires)
    schemas = tools_mod.get_schemas(workspace=None, scheduled=False)
    assert "workspace_map" in {s["function"]["name"] for s in schemas}
    schemas_sched = tools_mod.get_schemas(workspace=None, scheduled=True)
    assert "workspace_map" in {s["function"]["name"] for s in schemas_sched}


def test_tool_is_read_classified():
    from backend.agent.tools import tool_risk

    assert tool_risk("workspace_map") == "read"


def test_remote_workspace_not_mapped():
    """v1 boundary: a namespaced (remote) workspace answers honestly
    instead of building a second cache across the exec channel."""
    result = asyncio.run(
        wm.workspace_map("remote:somehost:C:/some/path", pattern="x")
    )
    assert "remote workspaces are not mapped" in result.get("info", "")


def test_legacy_remote_target_not_mapped(repo, monkeypatch):
    """#1428 review: with an active LEGACY connection and an unnamespaced
    workspace, the file tools forward to the host — the map must answer
    the same unsupported response instead of mapping the client's own
    directory, and the prompt fragment must stay empty (no client cache
    bytes ride the remote prompt)."""
    from backend.agent import remote as remote_mod

    class _StubHost:
        host_id = "stub-legacy"
        windows = True

    monkeypatch.setattr(
        remote_mod, "get_remote", lambda host_id=None: _StubHost()
    )
    result = asyncio.run(wm.workspace_map(str(repo), pattern="Scheduler"))
    assert "remote workspaces are not mapped" in result.get("info", "")
    assert "files" not in result
    # The fragment path honours the same target decision.
    from backend.agent import config as config_mod

    config_mod.save_config({"workspace_map": {"fragment_enabled": True}})
    asyncio.run(wm.get_map(str(repo)))  # warm the client cache
    assert wm.fragment_for_prompt(str(repo)) == ""


def test_cache_lives_outside_checkout(repo):
    path = wm.cache_path(str(repo))
    assert repo not in path.parents
    assert path.parent.name == "workspace-map"


def test_delete_cache_reverts_to_cold_build(repo):
    asyncio.run(wm.get_map(str(repo)))
    path = wm.cache_path(str(repo))
    assert path.exists()
    path.unlink()
    m, rebuilt = asyncio.run(wm.get_map(str(repo)))
    assert rebuilt is True
    assert "files" in m