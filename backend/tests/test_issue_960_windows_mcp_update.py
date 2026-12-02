"""Issue #960: the vendored windows-mcp copy moves 0.8.5 -> 0.9.0.

The vendored copy is the sandbox's PRIMARY GUI control plane and an
app-owned library, NOT a user tool — so the seeder must replace a stale
old-version tree rather than freeze it under copy-once. The launcher's
dep-install marker encodes the vendored version for the same reason.
"""

import json
from pathlib import Path

import pytest

from backend.agent import sandbox as sb


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("YAAH_SANDBOX_EXE", str(tmp_path / "WindowsSandbox.exe"))
    (tmp_path / "WindowsSandbox.exe").write_bytes(b"fake")
    monkeypatch.setattr(sb, "_base_dir", lambda: tmp_path / "sb")
    monkeypatch.setattr(sb, "toolkit_dir", lambda: tmp_path / "toolkit")
    monkeypatch.setattr(sb, "_SESSION", None)
    monkeypatch.setattr(sb, "_start_preview", lambda: None)
    monkeypatch.setattr(sb, "_stop_preview", lambda: None)
    monkeypatch.setattr(sb, "_sandbox_pids", list)
    return tmp_path


def _make_bundle(src: Path, version: str) -> None:
    (src / "vendor").mkdir(parents=True)
    (src / "vendor" / "windows_mcp").mkdir()
    (src / "vendor" / "windows_mcp" / "__init__.py").write_text("", encoding="utf-8")
    (src / "vendor" / f"windows_mcp-{version}.dist-info").mkdir()
    (src / "vendor" / f"windows_mcp-{version}.dist-info" / "METADATA").write_text(
        f"Version: {version}\n", encoding="utf-8")
    (src / "state.json").write_text(
        json.dumps({"tools": {"windows-mcp": {"version": version}}}),
        encoding="utf-8")


def test_dist_version_reads_from_dist_info(tmp_path):
    d = tmp_path / "vendor"
    (d / "windows_mcp").mkdir(parents=True)
    (d / "windows_mcp-0.9.0.dist-info").mkdir()
    assert sb._dist_version(d) == "0.9.0"
    assert sb._dist_version(tmp_path / "missing") == ""


def test_seed_replaces_stale_vendored_version(isolated, monkeypatch):
    """A toolkit frozen at 0.8.5 must be replaced when the bundle ships
    0.9.0 — copy-once alone would leave the old source in place forever."""
    src = isolated / "bundled"
    _make_bundle(src, "0.9.0")
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    tk = sb.toolkit_dir()
    tk.mkdir(parents=True, exist_ok=True)
    (tk / "vendor").mkdir()
    (tk / "vendor" / "windows_mcp").mkdir()
    (tk / "vendor" / "windows_mcp" / "__init__.py").write_text(
        "STALE-0.8.5", encoding="utf-8")
    (tk / "vendor" / "windows_mcp-0.8.5.dist-info").mkdir()
    (tk / "vendor" / "windows_mcp-0.8.5.dist-info" / "METADATA").write_text(
        "Version: 0.8.5\n", encoding="utf-8")
    # A user-registered tool must survive the vendor swap.
    (tk / "bin").mkdir()
    (tk / "bin" / "user-tool.cmd").write_text("@echo user", encoding="utf-8")

    sb.ensure_toolkit_seed()

    # Stale dist-info is gone; the current tree landed with fresh source.
    assert not (tk / "vendor" / "windows_mcp-0.8.5.dist-info").exists()
    assert (tk / "vendor" / "windows_mcp-0.9.0.dist-info").is_dir()
    assert (tk / "vendor" / "windows_mcp" / "__init__.py").read_text(
        encoding="utf-8") == ""  # re-copied from the bundle, not STALE
    # User content survives.
    assert (tk / "bin" / "user-tool.cmd").is_file()


def test_seed_keeps_current_vendored_version(isolated, monkeypatch):
    """Same version already installed: copy-once wins, nothing is touched."""
    src = isolated / "bundled"
    _make_bundle(src, "0.9.0")
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    tk = sb.toolkit_dir()
    tk.mkdir(parents=True, exist_ok=True)
    (tk / "vendor").mkdir()
    (tk / "vendor" / "windows_mcp").mkdir()
    (tk / "vendor" / "windows_mcp" / "__init__.py").write_text(
        "LOCAL-EDITS", encoding="utf-8")
    (tk / "vendor" / "windows_mcp-0.9.0.dist-info").mkdir()

    sb.ensure_toolkit_seed()

    # No replacement: the locally present (same-version) tree is preserved.
    assert (tk / "vendor" / "windows_mcp" / "__init__.py").read_text(
        encoding="utf-8") == "LOCAL-EDITS"


def test_seed_resyncs_vendor_on_launcher_bump_same_version(isolated, monkeypatch):
    """A launcher bump at the SAME vendor version (a vendor patch, e.g.
    the 0.9.0 comtypes.gen guard) must force a full vendor re-sync: the
    toolkit tree is cleared and re-copied from the bundle."""
    src = isolated / "bundled"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "windows-mcp-serve.ps1").write_text(
        "# launcher-version: 3\n", encoding="utf-8")
    _make_bundle(src, "0.9.0")
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    (src / "vendor" / "windows_mcp" / "infrastructure").mkdir()
    (src / "vendor" / "windows_mcp" / "infrastructure" /
     "thread_affinity.py").write_text("PATCHED\n", encoding="utf-8")

    tk = sb.toolkit_dir()
    tk.mkdir(parents=True, exist_ok=True)
    (tk / "bin").mkdir()
    (tk / "bin" / "windows-mcp-serve.ps1").write_text(
        "# launcher-version: 2\n", encoding="utf-8")
    (tk / "vendor").mkdir()
    (tk / "vendor" / "windows_mcp").mkdir()
    (tk / "vendor" / "windows_mcp" / "infrastructure").mkdir()
    (tk / "vendor" / "windows_mcp" / "infrastructure" /
     "thread_affinity.py").write_text("STALE-NO-PATCH\n", encoding="utf-8")
    (tk / "vendor" / "windows_mcp-0.9.0.dist-info").mkdir()

    sb.ensure_toolkit_seed()

    # The bundle's patched file landed over the stale one.
    patched = (tk / "vendor" / "windows_mcp" / "infrastructure" /
               "thread_affinity.py").read_text(encoding="utf-8").strip()
    assert patched == "PATCHED"
    assert (tk / "bin" / "windows-mcp-serve.ps1").read_text(
        encoding="utf-8") == "# launcher-version: 3\n"


def test_bundled_payload_is_090():
    """The shipped payload is 0.9.0 end to end: dist-info, state.json,
    INDEX.md and the requirements pin all agree."""
    src = sb.bundled_toolkit_source()
    assert src is not None
    vendor = src / "vendor"
    assert sb._dist_version(vendor) == "0.9.0"
    assert (vendor / "windows_mcp-0.9.0.dist-info" / "METADATA").is_file()
    state = json.loads((src / "state.json").read_text(encoding="utf-8"))
    assert state["tools"]["windows-mcp"]["version"] == "0.9.0"
    index = (src / "INDEX.md").read_text(encoding="utf-8")
    assert "windows-mcp | 0.9.0" in index
    reqs = (src / "vendor" / "windows-mcp-requirements.txt").read_text(
        encoding="utf-8-sig")
    assert "windows_mcp 0.9.0" in reqs
    # The 0.8.5 remnants are gone from the payload.
    assert not list(vendor.glob("windows_mcp-0.8.5.dist-info"))


def test_seed_force_syncs_obsolete_launcher(isolated, monkeypatch):
    """A toolkit launcher older than the bundled stamp (no stamp at all,
    e.g. pre-0.9.0) must be overwritten on seed — copy-once would freeze
    an obsolete launcher (python312 hardcoded) across upgrades."""
    src = isolated / "bundled"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "windows-mcp-serve.ps1").write_text(
        "# launcher-version: 2\nWrite-Host new\n", encoding="utf-8")
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    tk = sb.toolkit_dir()
    (tk / "bin").mkdir(parents=True)
    (tk / "bin" / "windows-mcp-serve.ps1").write_text(
        "$py = Join-Path $toolkit 'python312\\python.exe'\n", encoding="utf-8")

    written = sb.ensure_toolkit_seed()

    text = (tk / "bin" / "windows-mcp-serve.ps1").read_text(encoding="utf-8")
    assert "launcher-version: 2" in text
    assert "python312" not in text
    assert "bin/windows-mcp-serve.ps1" in written


def test_seed_keeps_stamped_launcher(isolated, monkeypatch):
    """Same stamp: the toolkit file is untouched (the launcher is
    app-owned, so an unstamped toolkit copy IS replaced — see the
    obsolete-launcher test — but a stamped, current copy is kept)."""
    src = isolated / "bundled"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "windows-mcp-serve.ps1").write_text(
        "# launcher-version: 2\nWrite-Host new\n", encoding="utf-8")
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    tk = sb.toolkit_dir()
    (tk / "bin").mkdir(parents=True)
    (tk / "bin" / "windows-mcp-serve.ps1").write_text(
        "# launcher-version: 2\nWrite-Host toolkit-copy\n", encoding="utf-8")

    written = sb.ensure_toolkit_seed()

    assert "toolkit-copy" in (
        tk / "bin" / "windows-mcp-serve.ps1").read_text(encoding="utf-8")
    assert "bin/windows-mcp-serve.ps1" not in written


def test_seed_partial_refresh_stays_retryable(isolated, monkeypatch):
    """If the old tree cannot be fully deleted (a surviving dist-info),
    the refresh must not be marked complete: wm_replaced reflects reality
    so the next seed retries the clear-and-re-copy instead of leaving a
    mixed vendor tree."""
    src = isolated / "bundled"
    _make_bundle(src, "0.9.0")
    monkeypatch.setattr(sb, "bundled_toolkit_source", lambda: src)

    tk = sb.toolkit_dir()
    tk.mkdir(parents=True, exist_ok=True)
    (tk / "vendor").mkdir()
    (tk / "vendor" / "windows_mcp").mkdir()
    (tk / "vendor" / "windows_mcp" / "__init__.py").write_text(
        "STALE-0.8.5", encoding="utf-8")
    (tk / "vendor" / "windows_mcp-0.8.5.dist-info").mkdir()
    (tk / "vendor" / "windows_mcp-0.8.5.dist-info" / "METADATA").write_text(
        "Version: 0.8.5\n", encoding="utf-8")

    # Simulate a failed delete: Windows refuses to remove the stale vendor
    # tree (a locked file), and rmtree is called with ignore_errors=True so
    # it swallows the error and leaves the dirs in place. The mock must
    # mirror that: with ignore_errors it no-ops on the stale tree (survives)
    # instead of deleting it, so the "refresh didn't complete" state is the
    # same on every platform. (Otherwise on a platform where the dirs delete
    # cleanly the stale version vanishes and the copy loop lands 0.9.0.)
    real_rmtree = sb.shutil.rmtree

    def failing_rmtree(path, *args, **kwargs):
        if (str(path).endswith("windows_mcp-0.8.5.dist-info")
                or str(path).endswith("windows_mcp")):
            if kwargs.get("ignore_errors"):
                return  # locked: the dir survives the ignored error
            raise OSError("simulated locked file")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(sb.shutil, "rmtree", failing_rmtree)

    sb.ensure_toolkit_seed()

    # The refresh didn't complete, so the toolkit still reports the stale
    # version (the retry condition stays true for the next seed).
    assert sb._dist_version(tk / "vendor") == "0.8.5"


def test_launcher_uses_versioned_dep_marker():
    """The launcher's pip marker must encode the vendored version, so a
    version bump forces a fresh dep install instead of reusing the old
    site-packages (and it must not hardcode the interpreter name)."""
    src = sb.bundled_toolkit_source()
    ps1 = (src / "bin" / "windows-mcp-serve.ps1").read_text(encoding="utf-8-sig")
    assert "windows-mcp-deps-ok-" in ps1
    assert "python312" in ps1  # still a fallback candidate
    assert "WMCP_PYTHON" in ps1
    # The old unversioned marker path is retired.
    assert r"vendor\.windows-mcp-deps-ok'" not in ps1
    assert '"vendor\\.windows-mcp-deps-ok"' not in ps1
