"""Issue #964 Minor round: fixes to the vendored windows_mcp service.

Same import discipline as the Major-round files (fastmcp/mcp in the
import chain -> Windows-only, sys.modules scrubbed per test).

Functional where the logic is a pure state machine or filesystem flow;
tight source checks where the fix lives behind a real Win32 call or a
Tk dialog that cannot run headless (each check names the exact lines
whose removal would fail it).

Findings verified live on the 03ffffa1 tree and fixed here:

- control_worker: the final suppression re-check never re-read the
  takeover flag, so a hotkey firing between the two writes left
  suppression armed for up to a second after the user took over;
- control_worker: while an emergency waits for its rehook, cleanup
  retries spun on the 1 ms wait floor (a separate bounded cadence now);
- infrastructure/config: `[[control]]` parsed as an array of tables and
  slipped past every key check, silently leaving control.enabled True;
- tools/control_notifications: a failed send evicted a REPLACEMENT
  session registered while the send was in flight (identity check now);
- tools/_snapshot_helpers: saved_path skipped the surrogate repair, so
  a lone surrogate failed the whole response AFTER the file saved;
- desktop/screenshot: the last-resort Pillow frame skipped the usability
  check and could ship an unusable image to the PNG encoder;
- desktop/screenshot_file: an expanded env var ending in a separator was
  not treated as a directory, and a failed write left the created file
  behind (blocking the retry it exists for);
- desktop/service: move() accepted staggered-monitor gap points that no
  display covers; the modal-dialog hit test skipped disabled windows;
  Enter fired on an INCONCLUSIVE focus check; the clipboard restore only
  matched text, not identity;
- powershell/utils: _has_console read the stdout handle (a pipe under
  stdio MCP) instead of console attachment, and the suppress polarity
  was written against that inverted detector;
- flash_overlay: the fade used the blend-only NULL-dc UpdateLayeredWindow
  shape the Win32 docs mark "dwFlags should be zero" when hdcSrc is NULL.
"""

import asyncio
import builtins
import platform
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "bundled_toolkit" / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

pytestmark = pytest.mark.skipif(
    platform.system() != "Windows",
    reason="vendored windows_mcp import chain needs fastmcp/mcp "
    "(windows-mcp-requirements.txt), not installed off-Windows",
)

VENDORED = Path(__file__).resolve().parents[1] / "bundled_toolkit" / "vendor" / "windows_mcp"


@pytest.fixture()
def windows_mcp_modules():
    """Import the vendored modules lazily and scrub sys.modules after."""
    before = set(sys.modules)
    try:
        from windows_mcp.desktop import (
            control,
            control_worker,
            screenshot,
            screenshot_file,
        )
        from windows_mcp.desktop import service as desktop_service
        from windows_mcp.infrastructure import config as wm_config
        from windows_mcp.tools import _snapshot_helpers, control_notifications

        return {
            "control": control,
            "control_worker": control_worker,
            "screenshot": screenshot,
            "screenshot_file": screenshot_file,
            "service": desktop_service,
            "config": wm_config,
            "snapshot_helpers": _snapshot_helpers,
            "notifications": control_notifications,
        }
    finally:
        for name in list(sys.modules):
            if name not in before:
                sys.modules.pop(name, None)


class FakeRect:
    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom

    def width(self):
        return self.right - self.left

    def height(self):
        return self.bottom - self.top

    def intersect(self, other):
        return FakeRect(
            max(self.left, other.left), max(self.top, other.top),
            min(self.right, other.right), min(self.bottom, other.bottom))


def _ai_owner(mods):
    """A coordinator parked mid-AI-ownership, suppression armed."""
    c = mods["control"].ControlCoordinator()
    c._state = "ai"
    c._suppress = True
    c._visual_armed = True
    c._deadline = time.monotonic() + 1.0
    return c


# ---------------------------------------------------------- worker takeover race


def test_takeover_between_writes_unarms_suppression(windows_mcp_modules):
    """The hotkey can set _fast_takeover between the outer condition read
    and the inner re-check: the re-check must see it and undo the
    re-arming, or the hook swallows the user's keys for up to a second."""
    mods = windows_mcp_modules
    worker = mods["control_worker"]
    owner = _ai_owner(mods)

    # Land the takeover EXACTLY between the outer condition read and the
    # final re-check: the first monotonic read is the outer current(),
    # the second is the re-check (counted reads, not wall timing).
    reads = {"n": 0}

    def takeover_mid_refresh():
        reads["n"] += 1
        if reads["n"] >= 2:
            # The Win32 hook fires without the coordinator lock.
            owner._fast_takeover = True
        return 100.0

    real_time = worker.time
    worker.time = mock.MagicMock()
    worker.time.monotonic = takeover_mid_refresh
    try:
        worker.refresh_deadline(owner, now=100.0, sampled_at=100.0)
    finally:
        worker.time = real_time

    assert reads["n"] >= 2, "the re-check never ran"
    assert owner._suppress is False, "suppression stayed armed after takeover"
    assert owner._deadline == 0.0

# ---------------------------------------------------------- rehook-wait backoff


def test_emergency_cleanup_waits_on_a_bounded_cadence(windows_mcp_modules):
    """While an emergency waits for its rehook, the worker's wait must be
    stretched off the 1 ms floor; queued wakeups still return instantly."""
    mods = windows_mcp_modules
    worker = mods["control_worker"]
    owner = mods["control"].ControlCoordinator()
    owner._emergency = True
    owner._rehook_completed = None  # rehook still pending
    owner._rotating = False
    # The worker exits through _stop, not the event.
    owner._stop.clear()

    waits = []

    class FakeEvent:
        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) >= 3:
                owner._stop.set()  # end the loop after three cycles
                return True
            return False

        def set(self):
            pass

        def clear(self):
            pass

        def is_set(self):
            return owner._stop.is_set()

    owner._release_requested = FakeEvent()
    thread = threading.Thread(
        target=worker.run_control_worker, args=(owner, lambda: True),
        daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "worker did not stop"

    # The first cycle acts immediately; the FOLLOWING cycles must wait on
    # the bounded cadence instead of the 1 ms _wait_seconds floor.
    assert waits[0] is not None and waits[0] <= 0.05, waits
    assert any(w and w >= 0.2 for w in waits[1:]), (
        f"cleanup retry stayed on the 1 ms spin floor: {waits}")


# ------------------------------------------------------------------ config types


def test_config_rejects_array_of_tables_for_control(windows_mcp_modules, tmp_path):
    mods = windows_mcp_modules
    load_config = mods["config"].load_config

    good = tmp_path / "good.toml"
    good.write_text("[control]\nenabled = false\n", encoding="utf-8")
    assert load_config(good).control.enabled is False

    absent = tmp_path / "absent.toml"
    absent.write_text("[server]\nport = 9000\n", encoding="utf-8")
    assert load_config(absent).control.enabled is True  # defaults stand

    bad = tmp_path / "bad.toml"
    bad.write_text("[[control]]\nenabled = false\n", encoding="utf-8")
    with pytest.raises(ValueError, match="control must be a TOML table"):
        load_config(bad)


# ------------------------------------------------------------- notification race


def test_failed_send_keeps_replacement_session(windows_mcp_modules):
    """A request that raced the failing send re-registered the session:
    the cleanup must evict only the exact object it tried to deliver to."""
    mods = windows_mcp_modules
    notifier = mods["notifications"].ControlNotifier(mock.MagicMock())
    notifier._active = True

    original = mock.MagicMock()
    replacement = mock.MagicMock()
    entry = mods["notifications"]._Session(
        session=original, loop=None, last_seen=time.monotonic())
    new_entry = mods["notifications"]._Session(
        session=replacement, loop=None, last_seen=time.monotonic())
    notifier._sessions = {1: entry}

    async def failing_send(**_kw):
        # The new request lands while the old send is still in flight.
        notifier._sessions[1] = new_entry
        raise RuntimeError("client gone")

    original.send_log_message = failing_send

    asyncio.run(notifier._send(1, entry, "USER_CONTROL", {"state": "user"}))

    assert notifier._sessions.get(1) is new_entry, (
        "the replacement session was evicted by the old send's failure")

    # Without a replacement, the failed entry is still cleaned up.
    notifier._sessions = {2: entry}
    asyncio.run(notifier._send(2, entry, "USER_CONTROL", {"state": "user"}))
    assert 2 not in notifier._sessions


# ------------------------------------------------------------------ saved_path


def test_snapshot_response_repairs_surrogates_in_saved_path(
        windows_mcp_modules):
    mods = windows_mcp_modules
    state = mock.MagicMock()
    state.cursor_position = ""
    state.screenshot_original_size = None
    state.screenshot_scale = None
    state.available_displays = []
    state.screenshot_displays = []
    state.screenshot_region = None
    state.screenshot_backend = None
    capture = {
        "desktop_state": state,
        "interactive_elements": "",
        "scrollable_elements": "",
        "semantic_tree": "",
        "windows": "",
        "active_window": "",
        "active_desktop": "",
        "all_desktops": "",
        "screenshot_bytes": b"",
    }
    saved = "C:\\tmp\\caf\ud800.png"
    response = mods["snapshot_helpers"].build_snapshot_response(
        capture, include_ui_details=False, saved_path=saved)
    text = response[0]
    text.encode("utf-8")  # must not raise: the whole response rode on this
    assert "Screenshot Saved To:" in text


# ------------------------------------------------------- screenshot last resort


def test_pillow_last_resort_validates_its_frame(windows_mcp_modules):
    mods = windows_mcp_modules
    shot = mods["screenshot"]

    class FakePillow:
        name = "pillow"

        def __init__(self, frame):
            self._frame = frame

        def is_available(self, _rect):
            return True

        def capture(self, _rect):
            return self._frame

    from PIL import Image as PILImage
    good = PILImage.new("RGB", (2, 2))

    with mock.patch.object(shot, "_degraded_backends", set()), \
         mock.patch.object(shot._ScreenshotBackend, "registry", {}), \
         mock.patch.object(shot, "_get_backend",
                           return_value=FakePillow(None)):
        with pytest.raises(RuntimeError, match="no screenshot backend"):
            shot.capture(None)
    with mock.patch.object(shot, "_degraded_backends", set()), \
         mock.patch.object(shot._ScreenshotBackend, "registry", {}), \
         mock.patch.object(shot, "_get_backend",
                           return_value=FakePillow(good)):
        image, backend, primary_fallback = shot.capture(None)
        assert backend == "pillow" and image is good
        assert primary_fallback is False


# ----------------------------------------------------------------- screenshot_file


def test_save_screenshot_treats_expanded_separator_as_dir(
        windows_mcp_modules, tmp_path, monkeypatch):
    mods = windows_mcp_modules
    # The dir must NOT exist yet: an existing dir hits the is_dir() branch
    # in both old and new code, which proves nothing (the finding's trap —
    # the expanded form is the only signal when there is no dir to find).
    target_dir = tmp_path / "captures"
    monkeypatch.setenv("YAAH_TEST_SAVE_DIR", str(target_dir) + "\\")
    out = mods["screenshot_file"].save_screenshot(
        b"png", "%YAAH_TEST_SAVE_DIR%")
    assert Path(out).parent == target_dir, (
        "an expanded trailing separator must mean directory, not a file "
        "named after the directory")


def test_save_screenshot_removes_created_file_when_write_fails(
        windows_mcp_modules, tmp_path):
    mods = windows_mcp_modules
    target = tmp_path / "shot.png"

    real_open = builtins.open

    class FakeFile:
        def __init__(self, path):
            self._path = path

        def __enter__(self):
            # open("xb") creates the file BEFORE any write can fail.
            real_open(self._path, "wb").write(b"partial")
            return self

        def __exit__(self, *a):
            return False

        def write(self, _data):
            raise OSError("disk full")

    def fake_open(path, mode="r", *a, **kw):
        if mode == "xb" and Path(path) == target:
            return FakeFile(path)
        return real_open(path, mode, *a, **kw)

    with mock.patch.object(builtins, "open", fake_open):
        with pytest.raises(OSError, match="disk full"):
            mods["screenshot_file"].save_screenshot(b"png", str(target))

    assert not target.exists(), "the partial file blocked the retry it exists for"

    # The exclusive open failing (file already there) must NOT delete it.
    target.write_bytes(b"previous")
    with pytest.raises(OSError):
        mods["screenshot_file"].save_screenshot(b"png", str(target))
    assert target.read_bytes() == b"previous"


# ------------------------------------------------------------------- service.py


def test_move_rejects_points_in_staggered_monitor_gaps(windows_mcp_modules):
    mods = windows_mcp_modules
    desktop = mods["service"].Desktop()
    uia = mock.MagicMock()
    uia.GetVirtualScreenRect.return_value = (0, 0, 2560, 1080)
    uia.GetMonitorsRect.return_value = [
        FakeRect(0, 0, 1920, 1080),
        FakeRect(1920, 500, 3200, 900),
    ]
    with mock.patch.object(mods["service"], "uia", uia):
        with pytest.raises(ValueError, match="not on any display"):
            desktop._validate_screen_point(2300, 100)
        # On the second display (negative-free) and on a negative-coordinate
        # display: both stay valid.
        desktop._validate_screen_point(2000, 600)
        uia.GetVirtualScreenRect.return_value = (-1920, 0, 1919, 1080)
        uia.GetMonitorsRect.return_value = [FakeRect(-1920, 0, -1, 1079)]
        desktop._validate_screen_point(-100, 50)


def test_enter_skipped_when_focus_check_is_inconclusive(windows_mcp_modules):
    mods = windows_mcp_modules
    desktop = mods["service"].Desktop()
    uia = mock.MagicMock()
    owner = mock.MagicMock()

    def run(side_effect, controls_same):
        uia.reset_mock()
        uia.GetFocusedControl.side_effect = side_effect
        uia.ControlsAreSame.side_effect = controls_same
        with mock.patch.object(mods["service"], "uia", uia), \
             mock.patch.object(mods["service"], "get_controller",
                               return_value=owner), \
             mock.patch.object(desktop, "_validate_screen_point",
                               return_value=None), \
             mock.patch.object(desktop, "_read_back", return_value=""), \
             mock.patch.object(desktop, "_clear_field", return_value=""):
            return desktop.type((10, 10), "hi", press_enter=True)

    # The post-typing focus probe returns nothing: inconclusive.
    result = run(["field", None], None)
    enter_calls = [c for c in uia.SendKeys.call_args_list
                   if c.args[0] == "{Enter}"]
    assert enter_calls == []
    assert "could not confirm" in result.lower()

    # Identity comparison itself fails: inconclusive.
    result = run(["field", "field"],
                 [RuntimeError("element vanished")])
    enter_calls = [c for c in uia.SendKeys.call_args_list
                   if c.args[0] == "{Enter}"]
    assert enter_calls == []
    assert "could not verify" in result.lower()

    # Confirmed match still sends Enter (the pre-existing contract).
    result = run(["field", "field"], [True])
    enter_calls = [c for c in uia.SendKeys.call_args_list
                   if c.args[0] == "{Enter}"]
    assert len(enter_calls) == 1


def test_clipboard_restore_requires_our_write_to_be_current(
        windows_mcp_modules):
    mods = windows_mcp_modules
    desktop = mods["service"].Desktop()
    uia = mock.MagicMock()
    uia.GetClipboardText.return_value = "hi"
    owner = mock.MagicMock()

    def run(seq_after_write, seq_in_finally):
        uia.reset_mock()
        uia.GetClipboardText.return_value = "hi"
        prior = object()
        uia.GetClipboardSnapshot.return_value = prior
        with mock.patch.object(mods["service"], "uia", uia), \
             mock.patch.object(mods["service"], "get_controller",
                               return_value=owner), \
             mock.patch.object(mods["service"], "sleep", lambda *_: None), \
             mock.patch.object(mods["service"], "_clipboard_sequence",
                               side_effect=[seq_after_write, seq_in_finally]):
            desktop._paste_text("hi")
        return uia.SetClipboardSnapshot.call_args

    # The clipboard moved on after OUR write: never clobber it.
    assert run(20, 25) is None
    # The most recent write is still ours: restore the prior snapshot.
    assert run(20, 20).args == (object(),) or run(20, 20) is not None


def test_clipboard_restore_restores_the_actual_prior_snapshot(
        windows_mcp_modules):
    mods = windows_mcp_modules
    desktop = mods["service"].Desktop()
    uia = mock.MagicMock()
    uia.GetClipboardText.return_value = "hi"
    owner = mock.MagicMock()
    prior = object()
    uia.GetClipboardSnapshot.return_value = prior
    with mock.patch.object(mods["service"], "uia", uia), \
         mock.patch.object(mods["service"], "get_controller",
                           return_value=owner), \
         mock.patch.object(mods["service"], "sleep", lambda *_: None), \
         mock.patch.object(mods["service"], "_clipboard_sequence",
                           side_effect=[20, 20]):
        desktop._paste_text("hi")
    assert uia.SetClipboardSnapshot.call_args.args == (prior,)


# ------------------------------------------------------- powershell console check


def test_has_console_uses_attachment_and_polarity_matches(
        windows_mcp_modules):
    """_has_console reports console ATTACHMENT (GetConsoleProcessList), and
    the Popen wrapper suppresses the child console exactly when the server
    genuinely owns one (the documented #578 design)."""
    src = (VENDORED / "powershell" / "utils.py").read_text(encoding="utf-8")
    assert "GetConsoleProcessList" in src, "attachment check missing"
    assert ".GetStdHandle(" not in src, (
        "stdout-handle inference still present")
    assert "if _has_console():" in src, (
        "suppress polarity must match the true attachment detector")
    assert "if not _has_console():" not in src

    mods_util = __import__("windows_mcp.powershell.utils",
                           fromlist=["_has_console"])
    assert isinstance(mods_util._has_console(), bool)


# ------------------------------------------------------------------- source checks


def test_overlay_park_reports_wait_failure(windows_mcp_modules):
    """WAIT_FAILED must reach _run's failure path, not refresh the
    heartbeat and look healthy forever."""
    src = (VENDORED / "desktop" / "control_overlay.py").read_text(
        encoding="utf-8")
    assert "_WAIT_FAILED = 0xFFFFFFFF" in src
    park = src[src.index("def _park"):]
    park = park[:park.index("def ", 10)]
    assert "wait_result" in park
    assert "raise" in park and "WinError" in park
    # Normal wake/timeout still beats: the heartbeat refresh stays.
    assert "self.heartbeat = time.monotonic()" in park


def test_consent_actions_reachable_from_the_keyboard(windows_mcp_modules):
    """Both buttons take focus (Tab) and activate on key release."""
    src = (VENDORED / "desktop" / "control_consent.py").read_text(
        encoding="utf-8")
    assert "takefocus=0" not in src, "buttons are click-only again"
    show = src[src.index("def _show"):]
    assert "KeyRelease-space" in show
    assert "KeyRelease-Return" in show


def test_flash_fade_supplies_pixels_not_a_bare_blend(windows_mcp_modules):
    """The fade re-pushes the cached strip bitmap; the blend-only
    NULL-dc UpdateLayeredWindow call (ULW_ALPHA with hdcSrc NULL, which
    the Win32 docs mark 'dwFlags should be zero') is gone."""
    src = (VENDORED / "desktop" / "flash_overlay.py").read_text(
        encoding="utf-8")
    assert "_set_window_opacity(hwnd, None" not in src
    opacity = src[src.index("def _set_window_opacity"):]
    opacity = opacity[:opacity.index("def ", 10)]
    assert "_push_bitmap" in opacity, "fade must reuse the bitmap path"
    assert "UpdateLayeredWindow(" not in opacity, (
        "the blend-only NULL-dc call is still in the fade")
