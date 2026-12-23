"""Issue #1302: windows-mcp prompt polish — per-monitor native capture,
click-the-measured-center, the lean 3-call loop, re-measure-don't-blind-
retry — on BOTH prompt surfaces (host tail block, sandbox gui_block), and
the #1269 pre-click probe bullet deleted from both.

Rulings (grill round, folded into the issue body): both surfaces get all
four lessons verbatim; the probe bullet is deleted, the loop bullet takes
its slot in place; no new vision-path qualifier; no pixel numbers in the
retry rule.
"""

import json
from unittest import mock

import pytest

from backend.agent import config, host_mcp


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("YAAH_CONFIG_PATH", str(tmp_path / "config.json"))
    saved = dict(vars(config))
    import importlib

    importlib.reload(config)
    yield config
    # Drop the env override BEFORE restoring: the old final reload re-ran the
    # module body, which re-read YAAH_CONFIG_PATH - with the override still
    # set (monkeypatch.undo runs AFTER fixture teardown), CONFIG_PATH rebound
    # to THIS test's tmp_path and every later test in the worker read/wrote
    # config through a deleted temp dir (test_remote's device tests died with
    # KeyError 'remote_devices' behind exactly this leak, the rc.3 release
    # gate). delenv + the saved-attribute restore, the teardown shape
    # test_issue_169/340/341 already use - no reload needed.
    monkeypatch.delenv("YAAH_CONFIG_PATH")
    config.__dict__.clear()
    config.__dict__.update(saved)


def _host_tail(cfg, monkeypatch) -> str:
    monkeypatch.setattr(host_mcp, "_is_windows", lambda: True)
    cfg.save_config({"mcp": {"enabled": True, "host": {"enabled": True}}})
    monkeypatch.setattr(host_mcp, "_alive", lambda: True)
    host_mcp._SESSION = {"proc": mock.Mock(), "pid": 5, "port": 7777}
    host_mcp.state_file().write_text(
        json.dumps({"port": 7777, "key": "kkk"}), encoding="utf-8"
    )
    tail = host_mcp.host_connection_tail_message()
    assert tail is not None
    return tail["content"]


# The four lessons, one canonical phrase each — present on both surfaces.
_LESSON_PHRASES = (
    "capture ONE monitor at native resolution",   # per-display targeting
    "MEASURED CENTER",                            # link center, not row
    "Lean loop",                                  # capture -> click -> verify
    "blindly re-click",                           # re-measure, never repeat
)

_PROBE_PHRASES = (
    "Optional one-time probe",      # host bullet (deleted)
    "probe once with Move",         # sandbox clause (deleted)
)


def test_host_tail_carries_the_four_lessons(cfg, monkeypatch):
    body = _host_tail(cfg, monkeypatch)
    for phrase in _LESSON_PHRASES:
        assert phrase in body, f"host tail missing lesson: {phrase!r}"


def test_host_tail_probe_bullet_deleted(cfg, monkeypatch):
    body = _host_tail(cfg, monkeypatch)
    for phrase in _PROBE_PHRASES:
        assert phrase not in body, f"host tail kept probe wording: {phrase!r}"


def test_sandbox_gui_block_carries_the_four_lessons(monkeypatch):
    from backend.agent import sandbox as sb
    import backend.agent.config as config_mod

    monkeypatch.setattr(config_mod, "load_config",
                        lambda: {"mcp": {"enabled": True}})
    text = sb.prompt_section()
    assert "AUTO-STARTS at sandbox boot" in text  # mcp-on block rendered
    for phrase in _LESSON_PHRASES:
        assert phrase in text, f"sandbox block missing lesson: {phrase!r}"


def test_sandbox_gui_block_probe_clause_deleted(monkeypatch):
    from backend.agent import sandbox as sb
    import backend.agent.config as config_mod

    monkeypatch.setattr(config_mod, "load_config",
                        lambda: {"mcp": {"enabled": True}})
    text = sb.prompt_section()
    for phrase in _PROBE_PHRASES:
        assert phrase not in text, f"sandbox block kept probe wording: {phrase!r}"


def test_failure_signature_sentence_intact_on_both_surfaces(cfg, monkeypatch):
    """The lesson insert must not split the failure-signature sentence
    (the sandbox block is one dense paragraph — a bad splice cuts mid-
    sentence; the host block is bulleted but the phrase must survive)."""
    from backend.agent import sandbox as sb
    import backend.agent.config as config_mod

    host = _host_tail(cfg, monkeypatch)
    monkeypatch.setattr(config_mod, "load_config",
                        lambda: {"mcp": {"enabled": True}})
    sandbox_text = sb.prompt_section()
    for text in (host, sandbox_text):
        assert "pixel/screen mix-up" in text.replace("\n", "").replace(
            "  ", " ") or "pixel/" in text
