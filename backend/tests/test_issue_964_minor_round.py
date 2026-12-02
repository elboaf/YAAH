"""Issue #964 Minor round: own-code fixes (sandbox seed stamp + stale
mcp.json cleanup) and the host-control settings card race.

Findings verified live on the 03ffffa1 tree and fixed here:

- a same-version vendor patch whose old-tree deletion PARTIALLY failed
  still advanced the launcher completion stamp, so the next seed saw
  version+stamp both current and never retried the refresh (the vendor
  tree stayed stale forever). The launcher now holds back with the
  vendor tree: both advance together once the refresh completes
  (sandbox._seed_locked);
- a boot with mcp.enabled off left the previous boot's mcp.json in the
  SHARED logs dir, pointing the sandbox agent at a server that no
  longer exists (sandbox.start_sync fresh-spawn path);
- the host-control card's initial GET could land AFTER a user edit and
  overwrite the just-saved value with the stale response (the
  MemoryToggle loaded/pending pattern; components.tsx).
"""

import json

import pytest

from backend.agent import config, sandbox as sb


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """The test_sandbox.py isolation contract: redirect every host-side
    location, a fake WindowsSandbox.exe via the YAAH_SANDBOX_EXE seam, a
    pristine module session, and no live VMs (adoption tests override)."""
    monkeypatch.setenv("YAAH_SANDBOX_EXE", str(tmp_path / "WindowsSandbox.exe"))
    (tmp_path / "WindowsSandbox.exe").write_bytes(b"fake")
    monkeypatch.setattr(sb, "_base_dir", lambda: tmp_path / "sb")
    monkeypatch.setattr(sb, "toolkit_dir", lambda: tmp_path / "toolkit")
    monkeypatch.setattr(sb, "_SESSION", None)
    monkeypatch.setattr(sb, "_start_preview", lambda: None)
    monkeypatch.setattr(sb, "_stop_preview", lambda: None)
    monkeypatch.setattr(sb, "_sandbox_pids", list)
    yield tmp_path


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("YAAH_CONFIG_PATH", str(tmp_path / "config.json"))
    import importlib

    saved = dict(vars(config))
    importlib.reload(config)
    yield config
    monkeypatch.delenv("YAAH_CONFIG_PATH")
    for key, value in saved.items():
        setattr(config, key, value)


def _make_bundle(src, stamp=5):
    """A minimal bundle: launcher at *stamp*, vendored windows_mcp 0.9.0."""
    (src / "bin").mkdir(parents=True, exist_ok=True)
    (src / "bin" / "windows-mcp-serve.ps1").write_text(
        f"# launcher-version: {stamp}\n", encoding="utf-8")
    (src / "vendor" / "windows_mcp").mkdir(parents=True, exist_ok=True)
    (src / "vendor" / "windows_mcp-0.9.0.dist-info").mkdir(
        parents=True, exist_ok=True)
    (src / "vendor" / "windows_mcp" / "__init__.py").write_text(
        "# vendor", encoding="utf-8")


def _seed_toolkit(src, stamp=5):
    """Pre-seed the toolkit directly (bypassing ensure_toolkit_seed)."""
    tk = sb.toolkit_dir()
    _make_bundle(tk, stamp=stamp)
    return tk


def test_seed_holds_launcher_stamp_back_when_vendor_refresh_fails(
        isolated, monkeypatch):
    """A same-version vendor patch whose deletion PARTIALLY failed must not
    advance the launcher stamp: the next seed must still retry the refresh."""
    src = isolated / "bundled"
    _make_bundle(src, stamp=5)
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    # Toolkit already holds: same version, stamp 4 (older), and a vendor
    # tree that resists deletion of ONE file (a running VM holds it open).
    tk = _seed_toolkit(src, stamp=4)
    (tk / "vendor" / "windows_mcp-0.8.5.dist-info").mkdir(parents=True)
    (tk / "vendor" / "windows_mcp" / "locked.py").write_text(
        "# old file", encoding="utf-8")

    real_rmtree = __import__("shutil").rmtree

    def failing_rmtree(path, *a, **kw):
        # Simulate Windows refusing the vendor-tree deletion (a running VM
        # holds files open): both the stale dist-info and the package dir
        # survive, which is exactly the partial-refresh state.
        s = str(path)
        if "windows_mcp-0.8.5.dist-info" in s or s.replace("\\", "/").endswith(
                "vendor/windows_mcp"):
            raise OSError("file in use")
        return real_rmtree(path, *a, **kw)

    monkeypatch.setattr(sb.shutil, "rmtree", failing_rmtree)

    written = sb.ensure_toolkit_seed()

    # The refresh is incomplete: the stale dist-info survives, no vendor
    # file was copied, and the launcher stamp is HELD BACK.
    assert (tk / "vendor" / "windows_mcp-0.8.5.dist-info").exists()
    assert "bin/windows-mcp-serve.ps1" not in written
    assert sb._launcher_version(
        tk / "bin" / "windows-mcp-serve.ps1") == 4


def test_seed_advances_launcher_stamp_after_successful_vendor_refresh(
        isolated, monkeypatch):
    """The pre-existing contract stays: a clean same-stamp vendor refresh
    advances the launcher stamp and re-copies the vendor tree."""
    src = isolated / "bundled"
    _make_bundle(src, stamp=5)
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    tk = _seed_toolkit(src, stamp=4)
    (tk / "vendor" / "windows_mcp-0.8.5.dist-info").mkdir(parents=True)
    (tk / "vendor" / "windows_mcp" / "__init__.py").write_text(
        "# stale", encoding="utf-8")

    sb.ensure_toolkit_seed()

    assert not (tk / "vendor" / "windows_mcp-0.8.5.dist-info").exists()
    assert sb._launcher_version(
        tk / "bin" / "windows-mcp-serve.ps1") == 5
    assert (tk / "vendor" / "windows_mcp" / "__init__.py").read_text(
        encoding="utf-8") == "# vendor"


def test_start_sync_removes_stale_mcp_json_when_mcp_disabled(
        cfg, isolated, monkeypatch):
    """A boot with mcp.enabled off must not leave the previous boot's
    mcp.json in the shared logs dir (the sandbox prompt points the agent
    at it)."""
    cfg.save_config({"sandbox": {"enabled": True},
                     "mcp": {"enabled": False}})
    sdir = isolated / "sb" / "ws"
    monkeypatch.setattr(sb, "session_dir", lambda ws: sdir)
    monkeypatch.setattr(sb, "POLL_INTERVAL", 0.01)

    logs = sdir / "logs"
    logs.mkdir(parents=True)
    (logs / "mcp.json").write_text(
        json.dumps({"url": "http://127.0.0.1:9", "auth": "Bearer stale"}),
        encoding="utf-8")

    spawned = []

    class _RunningProc:
        pid = 42

        def poll(self):
            return None  # the VM stays up until readiness lands

    def fake_spawn(exe, wsb, lg):
        spawned.append(lg)
        (lg / "init.log").write_text(
            "yaah-sandbox-ready", encoding="utf-8")
        return _RunningProc()

    monkeypatch.setattr(sb, "_spawn", fake_spawn)

    r = sb.start_sync(r"C:\proj")
    assert "error" not in r, r
    assert spawned, "fresh spawn expected (no adoption)"
    assert not (logs / "mcp.json").exists(), \
        "stale mcp.json survived a disabled boot"


def test_start_sync_leaves_adopted_session_files_alone(
        cfg, isolated, monkeypatch):
    """Adoption (a VM from a previous app session answering the handshake)
    must not touch the mapped dir's mcp.json — the running VM's own mcp.json
    is still live."""
    cfg.save_config({"sandbox": {"enabled": True},
                     "mcp": {"enabled": False}})
    sdir = isolated / "sb" / "ws"
    monkeypatch.setattr(sb, "session_dir", lambda ws: sdir)

    logs = sdir / "logs"
    logs.mkdir(parents=True)
    (logs / "mcp.json").write_text("{}", encoding="utf-8")
    (logs / "init.log").write_text(
        "yaah-sandbox-ready", encoding="utf-8")

    monkeypatch.setattr(sb, "_sandbox_pids", lambda: [4242])
    monkeypatch.setattr(sb, "_try_adopt", lambda logs_dir: True)

    r = sb.start_sync(r"C:\proj")
    assert "error" not in r, r
    assert (logs / "mcp.json").exists(), "adoption must not clean mcp.json"
