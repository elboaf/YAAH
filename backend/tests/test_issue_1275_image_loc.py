"""Issue #1275: server-side image-pixel coordinates + cursor on plain screenshots.

Two fixes to the vendored windows_mcp server, both driven by a real
failure (2026-12-19 desktop session): the model read image pixels off the
attached screenshot and passed them to Click as screen coordinates, doing
the image-to-screen arithmetic itself on every click.

- ``tools/input.py`` accepts ``loc="image:x,y"`` on Click/Type/Move/Scroll
  and converts through the CURRENT DesktopState (scale, origin). The reply
  reports both coordinate spaces. A screenshot whose scale/extent no
  longer matches the live capture area is rejected, never silently stale.
- ``desktop/service.py`` draws the cursor marker on the PLAIN screenshot
  path too (it only existed on annotated Snapshots), so the
  "Move, screenshot, confirm" probe is not blind.

The vendored copy is Windows-only (pywin32/comtypes/fastmcp import chain),
so the whole module is skipped off-Windows, per test_issue_962.
"""

import asyncio
import platform
import sys
from pathlib import Path
from unittest import mock

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "bundled_toolkit" / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

pytestmark = pytest.mark.skipif(
    platform.system() != "Windows",
    reason="vendored windows_mcp import chain is Windows-only "
    "(pywintypes/comtypes/fastmcp); it runs in the Windows sandbox VM",
)


@pytest.fixture()
def vendor_modules():
    """Import the vendored modules lazily; scrub sys.modules after.

    The import drags mss/dxcam into sys.modules, tripping test_issue_339's
    "no hook libraries loaded" guard elsewhere in the suite (the #962
    lesson).
    """
    before = set(sys.modules)
    try:
        from windows_mcp.desktop import service
        from windows_mcp.desktop import views
        from windows_mcp.tools import input as input_tools
        from windows_mcp.tree import views as tree_views

        return {
            "service": service,
            "views": views,
            "input": input_tools,
            "tree_views": tree_views,
        }
    finally:
        for name in list(sys.modules):
            if name not in before:
                sys.modules.pop(name, None)


# ---------------------------------------------------------- image: resolver


def _desktop(mods, state):
    return mock.Mock(desktop_state=state)


def _state(mods, *, orig_w, orig_h, scale, region=None, origin=(0, 0),
           captured_rect="auto"):
    """captured_rect: a (l,t,r,b) tuple, None (unknown), or "auto" (derive:
    region -> the region's rect; full -> the origin plus the orig size)."""
    if captured_rect == "auto":
        if region is not None:
            captured_rect = (region.left, region.top, region.right, region.bottom)
        else:
            captured_rect = (origin[0], origin[1],
                             origin[0] + orig_w, origin[1] + orig_h)
    return mods["views"].DesktopState(
        active_desktop={},
        all_desktops=[],
        active_window=None,
        windows=[],
        screenshot_original_size=mods["views"].Size(width=orig_w, height=orig_h),
        screenshot_scale=scale,
        screenshot_region=region,
        screenshot_origin=origin,
        screenshot_captured_rect=captured_rect,
    )


def _region(mods, left, top, right, bottom):
    tv = mods["tree_views"]
    return tv.BoundingBox(
        left=left, top=top, right=right, bottom=bottom,
        width=right - left, height=bottom - top,
    )


def test_image_loc_converts_with_scale_and_offset(vendor_modules):
    """#1275's exact shape: a region capture starting at screen
    (-1920, -1440), downscaled. Image pixel (600, 300) of a 640x480 image
    of a 1920x1440 area must resolve inside that region."""
    mods = vendor_modules
    region = _region(mods, -1920, -1440, 0, 0)
    # The capture is 1920x1440 (the producer's pre-resize size); at scale
    # 1/3 the attached image is 640x480. Image pixel (600, 300) of that
    # image must resolve inside the region.
    state = _state(mods, orig_w=1920, orig_h=1440, scale=1.0 / 3.0, region=region,
                   origin=(-1920, -1440))
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(-1920, -1440, 1920, 1440)):
        result = mods["input"]._resolve_image_loc(_desktop(mods, state), "image:600,300")
    # 600 * 3 = 1800 -> -1920 + 1800 = -120; 300 * 3 = 900 -> -1440 + 900 = -540.
    assert result == [-120, -540]


def test_image_loc_rejects_stale_full_capture(vendor_modules):
    """A full-virtual-screen capture whose size no longer matches the live
    screen (display reconfiguration) must be rejected, not converted."""
    mods = vendor_modules
    state = _state(mods, orig_w=640, orig_h=360, scale=1.0 / 3.0, origin=(0, 0))
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(-1920, -1440, 2560, 1440)):
        with pytest.raises(ValueError, match="stale"):
            mods["input"]._resolve_image_loc(_desktop(mods, state), "image:10,10")


def test_image_loc_accepts_fresh_full_capture(vendor_modules):
    mods = vendor_modules
    # The captured rect must match the live virtual rect exactly: the full
    # capture covers the WHOLE virtual screen, so the fixture's rect is the
    # live rect, not origin+image-size (the image is downscaled).
    state = _state(mods, orig_w=1280, orig_h=720, scale=0.5, origin=(-1920, -1440),
                   captured_rect=(-1920, -1440, 2560, 1440))
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(-1920, -1440, 2560, 1440)):
        result = mods["input"]._resolve_image_loc(_desktop(mods, state), "image:100,50")
    assert result == [-1720, -1340]


def test_image_loc_region_keeps_its_origin(vendor_modules):
    """A region capture converts against the region's own origin even when
    the live virtual screen has moved (regions do not follow reconfigs)."""
    mods = vendor_modules
    region = _region(mods, 0, 0, 640, 480)
    state = _state(mods, orig_w=640, orig_h=480, scale=1.0, region=region)
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(-1920, -1440, 2560, 1440)):
        result = mods["input"]._resolve_image_loc(_desktop(mods, state), "image:10,10")
    assert result == [10, 10]


def test_image_loc_requires_screenshot(vendor_modules):
    mods = vendor_modules
    state = mods["views"].DesktopState(
        active_desktop={}, all_desktops=[], active_window=None, windows=[]
    )
    with pytest.raises(ValueError, match="Screenshot"):
        mods["input"]._resolve_image_loc(_desktop(mods, state), "image:10,10")


def test_image_loc_bounds_use_returned_image_dimensions(vendor_modules):
    """A downscaled capture's bounds are the dimensions the caller RECEIVED:
    a 1000x1000 capture at scale 0.5 returns a 500x500 image, so image:600,100
    is outside the pixels the model saw even though it fits the pre-resize
    capture (CodeRabbit round on #1281)."""
    mods = vendor_modules
    region = _region(mods, 0, 0, 1000, 1000)
    state = _state(mods, orig_w=1000, orig_h=1000, scale=0.5, region=region,
                   origin=(0, 0))
    desktop = _desktop(mods, state)
    with pytest.raises(ValueError, match="outside"):
        mods["input"]._resolve_image_loc(desktop, "image:600,100")
    # Inside the returned 500x500 image still converts: 200,100 at scale 0.5
    # -> (400,200) + origin.
    assert mods["input"]._resolve_image_loc(desktop, "image:200,100") == [400, 200]


def test_image_loc_rejects_unknown_captured_rect(vendor_modules):
    """A capture whose true rectangle is unknown (the Pillow primary-screen
    fallback) must reject image: conversion instead of converting against a
    guessed origin (CodeRabbit round on #1281)."""
    mods = vendor_modules
    state = _state(mods, orig_w=1920, orig_h=1080, scale=1.0, origin=(0, 0),
                   captured_rect=None)
    with pytest.raises(ValueError, match="rectangle is unknown"):
        mods["input"]._resolve_image_loc(_desktop(mods, state), "image:10,10")


def test_image_loc_rejects_extent_change_same_origin(vendor_modules):
    """An origin-preserving layout change (same origin, different extent)
    is stale too: the stored rect is compared against the live virtual rect,
    not just the origin (CodeRabbit round on #1281)."""
    mods = vendor_modules
    # Capture at (0,0)-(1920,1080); live screen is now (0,0)-(2560,1440).
    state = _state(mods, orig_w=1920, orig_h=1080, scale=1.0, origin=(0, 0),
                   captured_rect=(0, 0, 1920, 1080))
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(0, 0, 2560, 1440)):
        with pytest.raises(ValueError, match="stale"):
            mods["input"]._resolve_image_loc(_desktop(mods, state), "image:10,10")


def test_image_loc_rejects_out_of_bounds_and_malformed(vendor_modules):
    mods = vendor_modules
    state = _state(mods, orig_w=640, orig_h=480, scale=1.0,
                   region=_region(mods, 0, 0, 640, 480))
    desktop = _desktop(mods, state)
    with pytest.raises(ValueError, match="outside"):
        mods["input"]._resolve_image_loc(desktop, "image:700,10")
    with pytest.raises(ValueError, match="Invalid image location"):
        mods["input"]._resolve_image_loc(desktop, "image:abc,10")
    with pytest.raises(ValueError, match="Invalid image location"):
        mods["input"]._resolve_image_loc(desktop, "image:10 20")


def test_image_loc_passes_through_non_image_strings(vendor_modules):
    """Plain screen-coordinate strings (the _as_loc JSON-list case) must
    not be swallowed by the image: resolver."""
    mods = vendor_modules
    assert mods["input"]._resolve_image_loc(mock.Mock(), "[100, 200]") is None
    assert mods["input"]._resolve_image_loc(mock.Mock(), [100, 200]) is None
    assert mods["input"]._resolve_image_loc(mock.Mock(), None) is None


# ------------------------------------------------- tool wiring (Click/Move)


def _fake_mcp():
    """Collect tool functions instead of registering them with fastmcp."""
    tools = {}

    class FakeMcp:
        def tool(self, **_kwargs):
            def deco(func):
                tools[func.__name__] = func
                return func
            return deco

    return FakeMcp(), tools


def _register_input(mods, desktop):
    fake, tools = _fake_mcp()
    mods["input"].register(fake, get_desktop=lambda: desktop, get_analytics=lambda: None)
    return tools


def test_click_tool_image_loc_reports_both_spaces(vendor_modules):
    mods = vendor_modules
    desktop = mock.Mock()
    desktop.desktop_state = _state(
        mods, orig_w=640, orig_h=480, scale=0.5,
        region=_region(mods, -1920, -1440, -640, -480),
        origin=(-1920, -1440),
    )
    desktop.click.return_value = None
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(-1920, -1440, 1920, 1440)):
        tools = _register_input(mods, desktop)
        reply = asyncio.run(tools["click_tool"](loc="image:100,150"))
    # pixel (100,150) at scale 0.5 -> (200,300) + origin (-1920,-1440).
    desktop.click.assert_called_once_with(loc=[-1720, -1140], button="left", clicks=1)
    assert "(-1720,-1140)" in reply
    assert "image pixel (100,150)" in reply
    assert "image pixel (100,150)" in reply


def test_move_tool_json_string_from_loc_is_preserved(vendor_modules):
    """from_loc as a JSON-stringified list (the _as_loc compat case) must
    still decode: pre-#1281 _as_loc handled it; treating it as an omitted
    start made drag=True press at the CURRENT cursor (CodeRabbit round)."""
    mods = vendor_modules
    desktop = mock.Mock()
    desktop.desktop_state = _state(
        mods, orig_w=640, orig_h=480, scale=1.0,
        region=_region(mods, 0, 0, 640, 480), origin=(0, 0),
    )
    desktop.drag.return_value = {"start": [100, 200], "duration": None}
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(0, 0, 1920, 1080)):
        tools = _register_input(mods, desktop)
        reply = asyncio.run(
            tools["move_tool"](loc=[400, 300], drag=True, from_loc="[100,200]")
        )
    desktop.drag.assert_called_once_with([400, 300], from_loc=[100, 200],
                                         duration=None)
    assert "Dragged from (100,200) to (400,300)" in reply


def test_move_tool_image_loc(vendor_modules):
    mods = vendor_modules
    desktop = mock.Mock()
    desktop.desktop_state = _state(
        mods, orig_w=640, orig_h=480, scale=1.0,
        region=_region(mods, 0, 0, 640, 480), origin=(0, 0),
    )
    with mock.patch.object(mods["input"].uia, "GetVirtualScreenRect",
                           return_value=(0, 0, 1920, 1080)):
        tools = _register_input(mods, desktop)
        reply = asyncio.run(tools["move_tool"](loc="image:20,30"))
    desktop.move.assert_called_once_with([20, 30])
    assert "Moved the mouse pointer to (20,30)" in reply


# ------------------------------------------------------- cursor on capture


class _FakeCaptureContext:
    """Null-context stand-in for get_screenshot's overlay suspend."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _patch_capture(mods, service, image, cursor):
    """Patch get_state's externals for a plain-Screenshot capture: overlay,
    flash and controller no-ops; capture returns a fixed image; the cursor
    position is fixed."""
    fake_controller = mock.Mock()
    fake_controller.pause_for_capture.return_value = 1
    return [
        mock.patch.object(service, "get_controller", return_value=fake_controller),
        mock.patch.object(service.control_overlay, "suspend_for_capture",
                          return_value=_FakeCaptureContext()),
        mock.patch.object(service.flash_overlay, "cancel_active_flash", return_value=True),
        mock.patch.object(service.flash_overlay, "show_capture_flash"),
        mock.patch.object(service.screenshot_capture, "capture",
                          return_value=(image.copy(), "test", False)),
        mock.patch.object(service.Desktop, "get_cursor_location",
                          return_value=cursor),
    ]


def test_plain_screenshot_draws_cursor_marker(vendor_modules):
    """Plain get_state with use_vision=True must draw the cursor marker;
    a capture WITHOUT a cursor position must not."""
    from PIL import Image

    mods = vendor_modules
    service = mods["service"]

    def run_capture(cursor):
        image = Image.new("RGB", (200, 100), (10, 20, 30))
        patches = _patch_capture(mods, service, image, cursor)
        for patch in patches:
            patch.start()
        try:
            with mock.patch.object(service, "get_current_desktop",
                                   return_value={"name": "Default"}), \
                 mock.patch.object(service, "get_all_desktops",
                                   return_value=[{"name": "Default"}]), \
                 mock.patch.object(service.uia, "GetVirtualScreenRect",
                                   return_value=(0, 0, 200, 100)):
                svc = service.Desktop()
                state = svc.get_state(use_vision=True, use_ui_tree=False,
                                      use_annotation=False)
            return state.screenshot, image
        finally:
            for patch in patches:
                patch.stop()

    drawn, original = run_capture((100, 50))
    clean, _ = run_capture(None)
    # The marker paints red pixels; the original capture has none.
    assert drawn.tobytes() != original.tobytes()
    assert clean.tobytes() == original.tobytes()


def test_annotated_path_draws_marker_once(vendor_modules):
    """The annotated path must NOT draw its own pre-resize marker: the
    post-resize block in get_state is the single draw site, so a scaled
    annotated capture shows exactly one marker (CodeRabbit round on #1281).

    Checks the source contract directly: get_annotated_screenshot no longer
    calls _draw_cursor_marker, and get_state's post-resize block does.
    """
    import inspect

    mods = vendor_modules
    annotated_src = inspect.getsource(mods["service"].Desktop.get_annotated_screenshot)
    assert "_draw_cursor_marker" not in annotated_src, (
        "get_annotated_screenshot must not draw the cursor marker itself"
    )
    state_src = inspect.getsource(mods["service"].Desktop.get_state)
    assert "_draw_cursor_marker" in state_src, (
        "get_state's post-resize block is the single marker draw site"
    )


def test_primary_fallback_flag_travels_with_each_capture(vendor_modules):
    """The fallback flag must be PER-CAPTURE, not a module global that a
    later successful capture inherits (CodeRabbit follow-up on the #1281
    fix): Pillow falls back to the primary screen, then the next full
    capture succeeds with another backend -- that capture must convert,
    and the fallback capture must not."""
    from PIL import Image

    mods = vendor_modules
    service = mods["service"]
    screenshot_mod = service.screenshot_capture

    # Capture 1: Pillow primary-screen fallback -> captured rect unknown.
    image = Image.new("RGB", (200, 100), (10, 20, 30))
    patches = _patch_capture(mods, service, image, (100, 50))
    # Override the capture patch: Pillow returns the primary-fallback flag.
    patches.append(
        mock.patch.object(screenshot_mod, "capture",
                          return_value=(image.copy(), "pillow", True))
    )
    for patch in patches:
        patch.start()
    try:
        with mock.patch.object(service, "get_current_desktop",
                               return_value={"name": "Default"}),              mock.patch.object(service, "get_all_desktops",
                               return_value=[{"name": "Default"}]),              mock.patch.object(service.uia, "GetVirtualScreenRect",
                               return_value=(0, 0, 200, 100)):
            svc = service.Desktop()
            state_fb = svc.get_state(use_vision=True, use_ui_tree=False,
                                     use_annotation=False)
    finally:
        for patch in patches:
            patch.stop()
    assert state_fb.screenshot_captured_rect is None, (
        "primary-fallback capture must record an unknown rect"
    )

    # Capture 2: a DIFFERENT backend succeeds with no fallback -> the state
    # must carry the virtual rect, not inherit capture 1's unknown rect.
    patches2 = _patch_capture(mods, service, image, (100, 50))
    patches2.append(
        mock.patch.object(screenshot_mod, "capture",
                          return_value=(image.copy(), "mss", False))
    )
    for patch in patches2:
        patch.start()
    try:
        with mock.patch.object(service, "get_current_desktop",
                               return_value={"name": "Default"}),              mock.patch.object(service, "get_all_desktops",
                               return_value=[{"name": "Default"}]),              mock.patch.object(service.uia, "GetVirtualScreenRect",
                               return_value=(0, 0, 200, 100)):
            svc = service.Desktop()
            state_ok = svc.get_state(use_vision=True, use_ui_tree=False,
                                     use_annotation=False)
    finally:
        for patch in patches2:
            patch.stop()
    assert state_ok.screenshot_captured_rect == (0, 0, 200, 100), (
        "a clean capture after a fallback must NOT inherit the stale flag"
    )


def test_cursor_marker_static_method_paints(vendor_modules):
    from PIL import Image

    mods = vendor_modules
    image = Image.new("RGB", (100, 100), (0, 0, 0))
    mods["service"].Desktop._draw_cursor_marker(image, (50, 50))
    assert (255, 0, 0) in set(image.getdata())  # crosshair is red