"""#1428 review round 2 (group 2): arrow names, rename source paths, the
serialized budget, and the fragment's byte cap.

Verified against the tree before the fix:
- C: 'const Scheduler = (job) => job' indexed as ('job', 'def') - the
  identifier scan returned the body parameter, the declarator never ran.
- D: porcelain -z rename 'R  pkg/new.py\\0pkg/oldfoo.py' - the source field
  got the 'XY ' slice ('pkg/oldfoo.py' -> '/oldfoo.py') and never matched
  the map's keys: the renamed-away path stayed silently unflagged.
- E: the cost model counted raw signature characters; JSON escaping
  inflated the serialized result past the budget's character cap.
- F: the cap sliced CHARACTERS but the test pins BYTES - 799 ASCII + a
  3-byte ellipsis = 802 bytes over an 800-byte cap.
"""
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
    ws = tmp_path / "repo"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "scheduler.py").write_text(
        "class Scheduler:\n    def run(self):\n        return 1\n",
        encoding="utf-8")
    (ws / "notes.txt").write_text("not code\n", encoding="utf-8")
    _git(ws, "init", "-q", "-b", "master")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T", "add", "-A")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "-m", "init")
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    wm._DIRTY_CACHE.clear()
    return ws


# ---------------------------------------------------------------- C: arrow


def test_arrow_function_names_through_the_declarator(repo):
    """'const Scheduler = (job) => job' must index as Scheduler (def) -
    the body parameter 'job' is not a declaration name. The tree-sitter
    path is pinned when the grammars are installed (the bug lived there);
    the regex fallback (CI: grammars are opportunistic, not in
    requirements.txt) carries the same contract, so both paths are
    asserted explicitly."""
    (repo / "app.js").write_text(
        "const Scheduler = (job) => job\n"
        "function regular() {}\n"
        "class Thing {}\n", encoding="utf-8")
    text = (repo / "app.js").read_text(encoding="utf-8")
    ts_defs = wm._definitions_tree_sitter(text, "javascript")
    if ts_defs is not None:
        # The grammar path: the fix's own territory.
        names = [(d["name"], d["kind"]) for d in ts_defs]
        assert ("Scheduler", "def") in names
        assert ("job", "def") not in names
    fallback_defs = wm._definitions_regex(text, "_tslike")
    names = [(d["name"], d["kind"]) for d in fallback_defs]
    assert ("Scheduler", "def") in names
    assert ("job", "def") not in names
    # And the file-level index agrees on the declarator name.
    entry = wm._index_file(repo, repo / "app.js")
    names = [(s["name"], s["kind"]) for s in entry["symbols"]]
    assert ("Scheduler", "def") in names
    assert ("job", "def") not in names
    assert ("regular", "def") in names
    assert ("Thing", "class") in names


def test_anonymous_arrow_stays_unnamed(repo):
    """A genuinely anonymous arrow (no declarator) has no declaration
    name; the identifier scan must not invent one from the body."""
    (repo / "anon.js").write_text(
        "export default (a) => a * 2\n", encoding="utf-8")
    entry = wm._index_file(repo, repo / "anon.js")
    names = [s["name"] for s in entry["symbols"]]
    assert "a" not in names


# ---------------------------------------------------------------- D: rename


@pytest.mark.asyncio
async def test_rename_flags_both_paths_dirty(repo):
    """The porcelain -z rename source field carries no 'XY ' prefix: it
    must be consumed as part of the record, not sliced like a status
    entry. Both the new and the renamed-away path flag dirty; unrelated
    files stay clean."""
    (repo / "pkg" / "oldfoo.py").write_text("class Foo: pass\n")
    (repo / "pkg" / "other.py").write_text("class Other: pass\n")
    _git(repo, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "add", "-A")
    _git(repo, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "-m", "add files")
    _git(repo, "mv", "pkg/oldfoo.py", "pkg/new.py")
    dirty = wm._dirty_files(repo)
    assert "pkg/new.py" in dirty
    assert "pkg/oldfoo.py" in dirty
    assert not any("other" in p for p in dirty)


@pytest.mark.asyncio
async def test_rename_survives_the_workspace_coordinate_conversion(repo):
    """The source path goes through the same workspace-relative
    conversion as the status entry."""
    sub = repo / "pkg"
    (sub / "oldfoo.py").write_text("class Foo: pass\n")
    _git(repo, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "add", "-A")
    _git(repo, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "-m", "add")
    _git(repo, "mv", "pkg/oldfoo.py", "pkg/newfoo.py")
    dirty = wm._dirty_files(sub)
    # workspace root is repo/pkg: paths convert to "newfoo.py"/"oldfoo.py"
    assert "newfoo.py" in dirty
    assert "oldfoo.py" in dirty


# ---------------------------------------------------------------- E: budget


@pytest.mark.asyncio
async def test_serialized_result_stays_within_the_budget(repo):
    """Escape-heavy signatures (backslash/quote defaults on the def line)
    inflate under JSON serialization: the budget must measure the
    serialized form, not the raw characters."""
    heavy = ("\\" + "'") * 70
    for i in range(30):
        (repo / "pkg" / f"f{i}.py").write_text(
            f"def fn{i}(x='{heavy}'):\n    return x\n", encoding="utf-8")
    wm._INFLIGHT.clear()
    for budget in (200, 400, 1000):
        result = await wm.workspace_map(str(repo), pattern="fn",
                                        budget=budget)
        serialized = json.dumps(result)
        assert len(serialized) <= budget * wm._CHARS_PER_TOKEN, (
            f"budget {budget}: serialized {len(serialized)} chars over "
            f"the {budget * wm._CHARS_PER_TOKEN}-char cap"
        )




@pytest.mark.asyncio
async def test_serialized_result_stays_within_the_budget_non_ascii_paths(
        repo):
    r"""A non-ASCII PATH serializes as \uXXXX (six characters per
    character): the budget must measure the serialized path block too,
    not just the signatures."""
    name = "\u754c" * 70
    for i in range(10):
        (repo / "pkg" / f"{name}{i}.py").write_text(
            "def a():\n    return 1\n\n\ndef b():\n    return 2\n",
            encoding="utf-8")
    wm._INFLIGHT.clear()
    for budget in (200, 400, 1000):
        result = await wm.workspace_map(str(repo), pattern="",
                                        budget=budget)
        serialized = json.dumps(result)
        assert len(serialized) <= budget * wm._CHARS_PER_TOKEN, (
            f"budget {budget}: serialized {len(serialized)} chars over "
            f"the {budget * wm._CHARS_PER_TOKEN}-char cap"
        )




def test_serialized_budget_is_a_hard_bound_on_the_assembled_result():
    """The cost model can still undercount json.dumps by a few characters
    (fixed overhead + integer division): measured 6005 serialized chars
    against the 6000-char cap at budget 1500. The renderer now measures
    the assembled result and drops tail entries until it fits - this pins
    the bound directly on render_tool_result (no filesystem)."""
    import time as _t
    now = _t.time()
    files = [
        {
            "path": "f%04d.py" % i,
            "lang": "python",
            "refs": 0,
            "symbols": [
                {"name": "fn%d" % j, "signature": "def fn%d(): pass" % j}
                for j in range(12)
            ],
        }
        for i in range(300)
    ]
    m = {
        "files": files,
        "total_symbols": 3600,
        "built_at": now,
        "root": None,
        "skipped": 7,
        "truncated": True,
    }
    for budget in (200, 400, 1000, 1500, 2000):
        out = wm.render_tool_result(m, None, budget, set())
        serialized = json.dumps(out)
        assert len(serialized) <= budget * wm._CHARS_PER_TOKEN, (
            "budget %d: serialized %d chars over the %d-char cap"
            % (budget, len(serialized), budget * wm._CHARS_PER_TOKEN)
        )
        assert out["files"], "the bound must not drop every entry"


def test_serialized_budget_bound_survives_the_no_match_echo():
    """The no-match info echoes the pattern; the bound must hold on the
    SERIALIZED result for every budget, echo included."""
    import time as _t
    now = _t.time()
    m = {
        "files": [
            {"path": "a.py", "lang": "python", "refs": 0, "symbols": []}
            for _ in range(2)
        ],
        "total_symbols": 0,
        "built_at": now,
        "root": None,
    }
    for budget in (200, 400, 1000, 1500):
        for pattern in ("x" * 5000, "\u754c" * 5000):
            out = wm.render_tool_result(m, pattern, budget, set())
            serialized = json.dumps(out)
            assert len(serialized) <= budget * wm._CHARS_PER_TOKEN, (
                "budget %d: serialized %d chars over the %d-char cap"
                % (budget, len(serialized), budget * wm._CHARS_PER_TOKEN)
            )


@pytest.mark.asyncio
async def test_no_match_info_echo_is_bounded(repo):
    """The no-match info echoes the pattern: an unbounded echo serialized
    the result far over the budget's character cap (a 5000-character
    pattern produced a 5076-character info at budget 200)."""
    long_pattern = "x" * 5000
    result = await wm.workspace_map(str(repo), pattern=long_pattern,
                                    budget=200)
    serialized = json.dumps(result)
    assert len(serialized) <= 200 * wm._CHARS_PER_TOKEN
    assert result.get("info", "").endswith("file list follows")


# ---------------------------------------------------------------- F: cap


def test_fragment_cap_binds_utf8_bytes_with_non_ascii_names(repo,
                                                           monkeypatch):
    """The cap slices BYTES, marker included: a character slice could
    serialize over the byte cap (the ellipsis alone is 3 bytes)."""
    (repo / "pkg" / "unicode_names.py").write_text(
        "class café:\n    def naïve(self):\n        return 1\n\n\n"
        "class 日本語:\n    def 設定(self):\n        return 2\n",
        encoding="utf-8")
    config_mod.save_config({"workspace_map": {"fragment_enabled": True}})
    wm._INFLIGHT.clear()
    asyncio.run(wm.get_map(str(repo), rebuild=True))
    frag = wm.fragment_for_prompt(str(repo))
    assert frag
    assert len(frag.encode("utf-8")) <= (
        wm.FRAGMENT_TOKEN_CAP * wm._CHARS_PER_TOKEN)


def test_fragment_truncation_keeps_the_marker_within_the_cap(repo,
                                                             monkeypatch):
    """Force truncation with an oversized cache and pin the byte cap on
    the truncated text (marker included)."""
    config_mod.save_config({"workspace_map": {"fragment_enabled": True}})
    wm._INFLIGHT.clear()
    # A cache with more files/symbols than the fragment budget allows.
    files = []
    for i in range(60):
        files.append({
            "path": f"pkg/module_{i:03}.py",
            "lang": "python",
            "refs": 60 - i,
            "symbols": [
                {"name": f"symbol_{j}", "kind": "def",
                 "signature": f"def symbol_{j}():", "line": j + 1}
                for j in range(6)
            ],
        })
    cache = {
        "version": 1,
        "built_at": 1.0,
        "root": str(repo),
        "files": files,
        "total_symbols": sum(len(f["symbols"]) for f in files),
        "skipped": 0,
        "truncated": False,
    }
    text = wm._render_fragment(cache)
    assert text.endswith("\u2026")  # truncation actually happened
    assert len(text.encode("utf-8")) <= (
        wm.FRAGMENT_TOKEN_CAP * wm._CHARS_PER_TOKEN)
