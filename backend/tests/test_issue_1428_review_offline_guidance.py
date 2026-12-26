"""#1428 review round 2: the offline target guidance + the fold boundary.

Contracts:
- thread 5062292861: a namespaced workspace whose owning host is OFFLINE
  resolves host=None but still executes remotely; the workspace_map prose
  must carry the "not mapped" guidance (and the offline manifests with it).
- thread 5062292863: the fragment is transient (never persisted); the fold
  boundary must be set BEFORE its append so a mid-turn rebuild's captured
  tail block carries it.
"""
import asyncio
import inspect
import sys
from pathlib import Path

import pytest

from backend.agent import loop as loop_mod


def test_offline_namespaced_workspace_gets_not_mapped_guidance():
    """host is None (offline) but the namespace says remote: the local-map
    guidance must not ride a workspace whose executor answers 'not mapped'."""
    p = loop_mod._default_system_prompt(
        "remote:offline-host:C:/fixture/project")
    assert "not mapped for remote targets" in p
    assert "live symbol map of the local checkout" not in p


def test_local_workspace_keeps_the_live_map_guidance():
    p = loop_mod._default_system_prompt("C:/some/local/workspace")
    assert "live symbol map of the local checkout" in p


def test_offline_manifests_carry_the_not_mapped_guidance():
    """The committed win-remote-offline-* snapshots must not recommend the
    local map for a namespaced (offline) workspace."""
    import json

    manifest_dir = Path(__file__).resolve().parents[1] / "prompt_manifests"
    for combo in ("win-remote-offline-normal", "win-remote-offline-plan"):
        data = json.loads(
            (manifest_dir / f"{combo}.json").read_bytes())
        text = data.get("rendered_text", "")
        pos = text.find("workspace_map (")
        assert pos != -1, combo
        segment = text[pos:pos + 120]
        assert "not mapped for remote targets" in segment, combo
        assert "live symbol map of the local checkout" not in segment, combo


def test_fold_boundary_is_set_before_the_fragment_append():
    """#1428 review: _fold_tails_from must precede the fragment append -
    the fragment is transient, so a boundary set after it excluded it from
    the captured tail block and a mid-turn fold's rebuild dropped it."""
    src = inspect.getsource(loop_mod._run_agent_claimed)
    i_boundary = src.find("_fold_tails_from = len(messages)")
    i_fragment = src.find("map_fragment = await _workspace_map_fragment")
    assert i_boundary != -1 and i_fragment != -1
    assert i_boundary < i_fragment
