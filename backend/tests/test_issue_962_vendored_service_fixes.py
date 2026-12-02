"""Issue #962: three fixes to the vendored windows_mcp desktop service.

The vendored copy (backend/bundled_toolkit/vendor/windows_mcp) is an
app-owned library that runs inside the sandbox VM, so these tests import
it via PYTHONPATH and stub the two external surfaces it needs on the host:
the UIA layer (``windows_mcp.uia``) and the input-control ledger
(``get_controller``). They verify three correctness fixes:

- ``type(..., press_enter=True)`` sends {Enter} only while the edited
  field still has focus; if focus moved during typing it skips Enter and
  reports the change.
- ``_clear_field`` stops (returns a warning, sends no keys) when UIA
  cannot identify the focused element instead of deleting from whatever
  window happens to have focus.
- ``parse_region_selection`` clips a region to the screen bounds so a
  partially-overlapping region cannot trigger an oversized image
  allocation.
"""

import sys
from pathlib import Path
from unittest import mock

import pytest

VENDOR = Path(__file__).resolve().parents[1] / "bundled_toolkit" / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

from windows_mcp.desktop import service


class FakeRect:
    """A minimal Rect with just what the code under test calls."""

    def __init__(self, left, top, right, bottom):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self):
        return self.right - self.left

    def height(self):
        return self.bottom - self.top

    def intersect(self, other):
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        return FakeRect(left, top, right, bottom)


def make_fake_uia():
    uia = mock.MagicMock()
    uia.Rect.side_effect = lambda *args: FakeRect(*args)
    return uia


@pytest.fixture()
def svc():
    desktop = service.Desktop()
    owner = mock.MagicMock()
    return desktop, owner


def test_press_enter_sent_when_focus_still_on_field(svc):
    desktop, owner = svc
    uia = make_fake_uia()
    uia.GetFocusedControl.return_value = "field"

    with mock.patch.object(service, "uia", uia), \
         mock.patch.object(service, "get_controller", return_value=owner), \
         mock.patch.object(desktop, "_validate_screen_point", return_value=None), \
         mock.patch.object(desktop, "_read_back", return_value=""), \
         mock.patch.object(desktop, "_clear_field", return_value=""):
        desktop.type((10, 10), "hello", press_enter=True)

        enter_calls = [c for c in uia.SendKeys.call_args_list
                       if c.args[0] == "{Enter}"]
        assert len(enter_calls) == 1


def test_press_enter_skipped_when_focus_moved(svc):
    desktop, owner = svc
    uia = make_fake_uia()
    uia.GetFocusedControl.side_effect = ["field", "dialog"]
    uia.ControlsAreSame.return_value = False

    with mock.patch.object(service, "uia", uia), \
         mock.patch.object(service, "get_controller", return_value=owner), \
         mock.patch.object(desktop, "_validate_screen_point", return_value=None), \
         mock.patch.object(desktop, "_read_back", return_value=""), \
         mock.patch.object(desktop, "_clear_field", return_value=""):
        result = desktop.type((10, 10), "hello", press_enter=True)

        enter_calls = [c for c in uia.SendKeys.call_args_list
                       if c.args[0] == "{Enter}"]
        assert len(enter_calls) == 0
        assert "focus moved" in result.lower()


def test_clear_field_stops_when_unknown(svc):
    desktop, owner = svc
    uia = make_fake_uia()

    with mock.patch.object(service, "uia", uia), \
         mock.patch.object(service, "get_controller", return_value=owner):
        result = desktop._clear_field(None)

        assert "warning" in result.lower()
        assert uia.SendKeys.call_count == 0


def test_parse_region_clips_to_screen(svc):
    desktop, owner = svc
    uia = make_fake_uia()
    uia.GetVirtualScreenRect.return_value = (0, 0, 1920, 1080)

    with mock.patch.object(service, "uia", uia):
        result = desktop.parse_region_selection([0, 0, 5000, 5000])

        assert result.right <= 1920
        assert result.bottom <= 1080


def test_parse_region_unchanged_for_in_bounds(svc):
    """A region already inside the screen is returned unchanged."""
    desktop, owner = svc
    uia = make_fake_uia()
    uia.GetVirtualScreenRect.return_value = (0, 0, 1920, 1080)

    with mock.patch.object(service, "uia", uia):
        result = desktop.parse_region_selection([10, 20, 100, 200])

        assert result.left == 10
        assert result.top == 20
        assert result.right == 100
        assert result.bottom == 200
