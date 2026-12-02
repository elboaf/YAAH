"""Issue #961: a Settings checkbox to enable/disable the Windows-MCP
integration.

The flag is ``mcp.enabled`` in the global config — a top-level block
sibling to ``sandbox.enabled``, and the master switch for the whole
windows-mcp MCP surface (the sandbox GUI layer + host-side control,
#959). Default is ENABLED (the sandbox GUI layer has always auto-started;
this toggle must not regress it).

- ``config.load_config`` defaults ``mcp.enabled`` to True on fresh installs;
- ``sandbox.mcp_enabled()`` reads the flag (True on a partial/missing
  block);
- the sandbox bootstrap threads the flag into the VM: on, the windows-mcp
  auto-start + mcp.json are present; off, neither is;
- PUT /api/config validates ``mcp.enabled`` as a strict boolean (bool("false")
  is True in Python) and merges the block like memory does.

This is a power switch, NOT a server-registration surface (that was the
removed #957 feature) — no server config lives in the block.
"""

import pytest

from backend.agent import config, sandbox as sb


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """Reload config against a pristine temp config file."""
    monkeypatch.setenv("YAAH_CONFIG_PATH", str(tmp_path / "config.json"))
    import importlib

    saved = dict(vars(config))
    importlib.reload(config)
    yield config
    monkeypatch.delenv("YAAH_CONFIG_PATH")
    for key, value in saved.items():
        setattr(config, key, value)


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """Redirect host-side locations (same shape as test_sandbox's)."""
    monkeypatch.setenv("YAAH_SANDBOX_EXE", str(tmp_path / "WindowsSandbox.exe"))
    (tmp_path / "WindowsSandbox.exe").write_bytes(b"fake")
    monkeypatch.setattr(sb, "_base_dir", lambda: tmp_path / "sb")
    monkeypatch.setattr(sb, "toolkit_dir", lambda: tmp_path / "toolkit")
    monkeypatch.setattr(sb, "_SESSION", None)
    monkeypatch.setattr(sb, "_start_preview", lambda: None)
    monkeypatch.setattr(sb, "_stop_preview", lambda: None)
    monkeypatch.setattr(sb, "_sandbox_pids", list)
    return tmp_path


# ---------------------------------------------------------------- config flag


def test_mcp_enabled_by_default(cfg):
    assert cfg.load_config()["mcp"]["enabled"] is True


def test_mcp_flag_persists(cfg):
    cfg.save_config({"mcp": {"enabled": False}})
    assert cfg.load_config()["mcp"]["enabled"] is False


def test_mcp_block_wholesale_replaced(cfg, isolated, monkeypatch):
    """save_config replaces the top-level block (no partial merge, same as
    sandbox/memory). A later save that omits `enabled` drops the key from the
    stored block; the READER (mcp_enabled) then falls back to the default
    (True), so the flag can never stick at a stale value."""
    cfg.save_config({"mcp": {"enabled": False}})
    assert cfg.load_config()["mcp"]["enabled"] is False
    cfg.save_config({"mcp": {}})
    # The stored block no longer has the key...
    assert "enabled" not in (cfg.load_config()["mcp"] or {})
    # ...but the reader defaults to True.
    monkeypatch.setattr(sb.config_mod, "load_config", cfg.load_config)
    assert sb.mcp_enabled() is True


def test_mcp_enabled_reader_defaults_on(isolated, monkeypatch):
    """mcp_enabled() must survive a config with no mcp block at all
    (fresh install / partial user config)."""
    monkeypatch.setattr(sb.config_mod, "load_config",
                        lambda: {"sandbox": {}})
    assert sb.mcp_enabled() is True


def test_mcp_enabled_reader_honours_flag(isolated, monkeypatch):
    monkeypatch.setattr(sb.config_mod, "load_config",
                        lambda: {"mcp": {"enabled": False}})
    assert sb.mcp_enabled() is False


# ---------------------------------------------------------------- bootstrap gate


def test_bootstrap_starts_mcp_server_when_enabled(isolated, monkeypatch):
    monkeypatch.setattr(sb.config_mod, "load_config",
                        lambda: {"sandbox": {}, "mcp": {"enabled": True}})
    script = sb._bootstrap_script(mcp_enabled=True)
    assert "windows-mcp-serve.ps1" in script
    assert 'mcp.json' in script


def test_bootstrap_skips_mcp_server_when_disabled(isolated, monkeypatch):
    """Off: no auto-start, no mcp.json — the host loop gets no GUI
    surface to drive. The rest of the bootstrap (ready signal, command
    polling) is untouched."""
    monkeypatch.setattr(sb.config_mod, "load_config",
                        lambda: {"sandbox": {}, "mcp": {"enabled": False}})
    script = sb._bootstrap_script(mcp_enabled=False)
    # The gate must evaluate to false and the launcher/mcp.json must sit
    # behind it.
    # PowerShell 5.1 parses bare `true`/`false` as command names, not
    # booleans: emit `$true`/`$false` so the gate is a real boolean.
    assert "$mcpOn = $false" in script
    assert script.index("$mcpOn = $false") < script.index("windows-mcp-serve.ps1")
    assert "yaah-sandbox-ready" in script
    assert "cmd." in script  # command polling still there


def test_bootstrap_emits_powershell_booleans_not_command_names(isolated, monkeypatch):
    """PowerShell 5.1 parses bare `true`/`false` as command names, not
    booleans (about_Parsing). `$mcpOn = true` runs `true` as a command
    and the condition is never true, so the server never starts. Emit
    `$true`/`$false`; bare `true`/`false` must not appear."""
    enabled = sb._bootstrap_script(mcp_enabled=True)
    assert "$mcpOn = $true" in enabled
    assert "$mcpOn = true" not in enabled
    assert "$mcpOn = false" not in enabled
    disabled = sb._bootstrap_script(mcp_enabled=False)
    assert "$mcpOn = $false" in disabled
    assert "$mcpOn = true" not in disabled
    assert "$mcpOn = false" not in disabled


def test_write_session_files_threads_flag(isolated, monkeypatch):
    """The session-file writer reads mcp.enabled at start and threads it
    into the bootstrap it writes (a flag flip takes effect next boot)."""
    monkeypatch.setattr(sb.config_mod, "load_config",
                        lambda: {"sandbox": {}, "mcp": {"enabled": False}})
    # bundled_toolkit may be absent in the test env; seeding tolerates it.
    monkeypatch.setattr(sb, "ensure_toolkit_seed", lambda: [])
    sdir = isolated / "sb"
    from pathlib import Path

    wsb, boot, logs = sb._write_session_files(sdir, isolated)
    text = boot.read_text(encoding="utf-8")
    assert "$mcpOn = $false" in text
    assert "windows-mcp-serve.ps1" in text  # behind the gate, not at top level

    monkeypatch.setattr(sb.config_mod, "load_config",
                        lambda: {"sandbox": {}, "mcp": {"enabled": True}})
    sb._clean_logs(logs)
    sb._write_session_files(sdir, isolated)
    text = boot.read_text(encoding="utf-8")
    assert "$mcpOn = $true" in text


# ---------------------------------------------------------------- settings API


def test_settings_api_rejects_non_boolean_mcp_enabled(tmp_path, monkeypatch):
    """bool("false") is True in Python: a non-bool mcp.enabled must 422,
    not be silently coerced (same trip as memory.enabled)."""
    from fastapi.testclient import TestClient

    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    monkeypatch.setattr(mainmod, "save_config", cfgmod.save_config)
    from backend.main import app

    with TestClient(app) as client:
        for bad in ("false", "", 1, [True], {"enabled": True}):
            r = client.put("/api/config", json={"mcp": {"enabled": bad}})
            assert r.status_code == 422, (bad, r.status_code)
        r = client.put("/api/config", json={"mcp": {"enabled": False}})
        assert r.status_code == 200
        assert cfgmod.load_config()["mcp"]["enabled"] is False


def test_settings_api_mcp_roundtrip(tmp_path, monkeypatch):
    """PUT then GET: the flag persists and the GET view exposes the block."""
    from fastapi.testclient import TestClient

    from backend.agent import config as cfgmod

    monkeypatch.setattr(cfgmod, "CONFIG_PATH", tmp_path / "config.json")
    import backend.main as mainmod

    monkeypatch.setattr(mainmod, "load_config", cfgmod.load_config)
    monkeypatch.setattr(mainmod, "save_config", cfgmod.save_config)
    from backend.main import app

    with TestClient(app) as client:
        got = client.get("/api/config").json()
        assert got["mcp"]["enabled"] is True  # default on
        r = client.put("/api/config", json={"mcp": {"enabled": False}})
        assert r.status_code == 200
        got = client.get("/api/config").json()
        assert got["mcp"]["enabled"] is False
