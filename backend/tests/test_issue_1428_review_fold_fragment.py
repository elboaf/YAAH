import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.agent import loop as loop_mod
from backend.agent import workspace_map as wm
from backend.agent import config as config_mod
from backend.db.database import (
    add_message,
    create_conversation,
    delete_conversation,
)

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
    _git(ws, "init", "-q", "-b", "master")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T", "add", "-A")
    _git(ws, "-c", "user.email=t@t.local", "-c", "user.name=T",
         "commit", "-q", "-m", "init")
    monkeypatch.setenv("YAAH_DB_PATH", str(tmp_path / "agent.db"))
    wm._INFLIGHT.clear()
    config_mod.save_config({"workspace_map": {"fragment_enabled": True}})
    return ws


@pytest.mark.asyncio
async def test_fragment_survives_a_mid_turn_rebuild(repo):
    """#1428 review: the fragment rides the captured tail block, so a
    mid-turn fold's rebuild re-appends it. The boundary change alone is
    not enough - this drives the REAL rebuild and asserts the fragment is
    in the rebuilt prompt (the bot's requested coverage)."""
    cid = await create_conversation("1428-fragment-fold", str(repo))
    await add_message(cid, "user", "GOAL")
    for i in range(2):
        await add_message(cid, "assistant", f"round {i}")
    try:
        # Warm the map so the fragment renders real bytes.
        await wm.get_map(str(repo))
        fragment = await loop_mod._workspace_map_fragment(str(repo))
        assert fragment, "the fixture must produce a fragment"

        # The turn's live prompt shape: head, replay rows, the fragment
        # tail (appended BEFORE the boundary), then conversation rows.
        head = {"role": "system", "content": "HEAD"}
        replay_rows = await loop_mod.load_history(cid)
        fragment_msg = {"role": "user", "content": fragment}
        messages = [head, *replay_rows, fragment_msg]
        tail_block = messages[1 + len(replay_rows):]  # head is ONE message

        rebuilt = await loop_mod.rebuild_after_mid_turn_fold(
            messages, cid, tail_block, None,
        )
        assert rebuilt is not None
        assert any(
            m.get("content") == fragment for m in rebuilt
        ), "the fragment vanished from the rebuilt prompt"
        # and it sits in the tail zone (after the fresh replay).
        frag_idx = next(
            i for i, m in enumerate(rebuilt)
            if m.get("content") == fragment
        )
        replay_end = max(
            i for i, m in enumerate(rebuilt)
            if str(m.get("content") or "").startswith("round ")
        )
        assert frag_idx > replay_end
    finally:
        await delete_conversation(cid)
