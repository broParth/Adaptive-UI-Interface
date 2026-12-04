"""
Tests for OverlayController's cached multi-monitor lookup.

The controller is constructed without __init__ (no Tk windows); a stub root
supplies screen size and pointer position, and screeninfo.get_monitors and
time.monotonic are patched so refresh behaviour is deterministic.
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import overlay_manager
from overlay_manager import (
    OverlayController,
    MONITOR_CACHE_TTL,
    MONITOR_MISS_REFRESH_INTERVAL,
)


class _StubRoot:
    def __init__(self, screen_w, screen_h, px=0, py=0):
        self.screen_w, self.screen_h = screen_w, screen_h
        self.px, self.py = px, py

    def winfo_screenwidth(self):
        return self.screen_w

    def winfo_screenheight(self):
        return self.screen_h

    def winfo_pointerx(self):
        return self.px

    def winfo_pointery(self):
        return self.py


def _mon(x, y, w, h, primary=False):
    return SimpleNamespace(x=x, y=y, width=w, height=h, is_primary=primary)


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class MonitorCacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = _Clock()
        self.monitors = [_mon(0, 0, 1920, 1080, primary=True), _mon(1920, 0, 1920, 1080)]
        self.calls = 0

        def fake_get_monitors():
            self.calls += 1
            return list(self.monitors)

        patches = [
            patch("screeninfo.get_monitors", side_effect=fake_get_monitors),
            patch.object(overlay_manager.time, "monotonic", self.clock),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self.root = _StubRoot(1920, 1080)
        self.ctrl = OverlayController.__new__(OverlayController)
        self.ctrl.root = self.root
        self.ctrl.screen_w, self.ctrl.screen_h = 1920, 1080
        self.ctrl._cached_monitors = []
        self.ctrl._monitors_refreshed_at = 0.0
        self.ctrl._refresh_monitors()
        self.calls = 0  # count only lookups from here on

    def _at(self, x, y):
        self.root.px, self.root.py = x, y
        return self.ctrl._get_active_monitor()

    def test_finds_monitor_under_cursor_without_requery(self):
        self.assertEqual(self._at(100, 100).x, 0)
        self.assertEqual(self._at(2500, 500).x, 1920)
        self.assertEqual(self.calls, 0)

    def test_shared_edge_belongs_to_right_monitor(self):
        self.assertEqual(self._at(1920, 10).x, 1920)

    def test_dpi_scaling_maps_physical_to_logical(self):
        # 150% scaling: Tk sees 1280x720 for a 1920x1080 primary
        self.root.screen_w, self.root.screen_h = 1280, 720
        self.ctrl._refresh_monitors()
        m = self._at(1500, 100)
        self.assertEqual((m.x, m.y, m.width, m.height), (1280, 0, 1280, 720))

    def test_miss_triggers_refresh_and_finds_new_monitor(self):
        self.clock.t += MONITOR_MISS_REFRESH_INTERVAL
        self.monitors.append(_mon(-1920, 0, 1920, 1080))  # plugged in on the left
        m = self._at(-500, 100)
        self.assertEqual(m.x, -1920)
        self.assertEqual(self.calls, 1)

    def test_repeated_misses_are_throttled(self):
        self.clock.t += MONITOR_MISS_REFRESH_INTERVAL
        for _ in range(5):
            m = self._at(-500, 100)  # gap: no monitor ever covers this point
        self.assertEqual(self.calls, 1)
        self.assertEqual(m.x, 0)  # falls back to first monitor, never None

    def test_ttl_refresh_picks_up_resolution_change(self):
        self.monitors[0] = _mon(0, 0, 2560, 1440, primary=True)
        self.root.screen_w, self.root.screen_h = 2560, 1440
        self.assertEqual(self._at(100, 100).width, 1920)  # still cached
        self.clock.t += MONITOR_CACHE_TTL
        self.assertEqual(self._at(100, 100).width, 2560)
        self.assertEqual(self.ctrl.screen_w, 2560)

    def test_detection_failure_falls_back_to_primary_screen(self):
        with patch("screeninfo.get_monitors", side_effect=RuntimeError("boom")):
            self.ctrl._refresh_monitors()
        m = self._at(100, 100)
        self.assertEqual((m.x, m.y, m.width, m.height), (0, 0, 1920, 1080))

    def test_empty_cache_never_returns_none(self):
        self.ctrl._cached_monitors = []
        self.ctrl._monitors_refreshed_at = self.clock.t  # suppress refreshes
        self.assertIsNotNone(self._at(100, 100))


if __name__ == "__main__":
    unittest.main()
