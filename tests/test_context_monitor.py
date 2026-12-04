"""
Tests for foreground-context suppression (context_monitor.py) and how the
main loop hands display control back/forth (AdaptiveEngine._sync_effect_suppression).

No desktop access: the Win32 probe is replaced by a stub returning ForegroundInfo.
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from context_monitor import (
    AppContext,
    ContextMonitor,
    ForegroundInfo,
    evaluate,
    is_rect_covering,
)


class RectTests(unittest.TestCase):
    MON = (0, 0, 1920, 1080)

    def test_exact_cover(self):
        self.assertTrue(is_rect_covering((0, 0, 1920, 1080), self.MON))

    def test_overhang_still_covers(self):
        self.assertTrue(is_rect_covering((-8, -8, 1928, 1088), self.MON))

    def test_taskbar_gap_does_not_cover(self):
        self.assertFalse(is_rect_covering((0, 0, 1920, 1040), self.MON))

    def test_other_monitor(self):
        self.assertTrue(is_rect_covering((1920, 0, 3840, 1080), (1920, 0, 3840, 1080)))
        self.assertFalse(is_rect_covering((0, 0, 1920, 1080), (1920, 0, 3840, 1080)))


class EvaluateTests(unittest.TestCase):
    def test_normal_window_not_suppressed(self):
        ctx = evaluate(ForegroundInfo(process_name="code.exe"))
        self.assertFalse(ctx.suppress)
        self.assertEqual(ctx.summary, "code.exe")

    def test_borderless_fullscreen_suppressed(self):
        ctx = evaluate(ForegroundInfo(process_name="chrome.exe", covers_monitor=True))
        self.assertTrue(ctx.suppress)
        self.assertTrue(ctx.is_fullscreen)
        self.assertEqual(ctx.reason, "full-screen")

    def test_maximized_window_with_overhang_not_fullscreen(self):
        # Auto-hide taskbar: maximized window rect overhangs the monitor
        ctx = evaluate(ForegroundInfo(process_name="brave.exe", covers_monitor=True, is_maximized=True))
        self.assertFalse(ctx.suppress)

    def test_shell_reports_fullscreen(self):
        ctx = evaluate(ForegroundInfo(process_name="game.exe", shell_fullscreen=True))
        self.assertTrue(ctx.suppress)
        self.assertEqual(ctx.reason, "full-screen")

    def test_windowed_media_player_suppressed(self):
        ctx = evaluate(ForegroundInfo(process_name="vlc.exe"))
        self.assertTrue(ctx.suppress)
        self.assertTrue(ctx.is_media)
        self.assertEqual(ctx.reason, "media player")
        self.assertEqual(ctx.summary, "vlc.exe — media player")

    def test_own_process_never_suppressed(self):
        # Our full-screen IDLE overlay / dashboard must not suppress ourselves
        ctx = evaluate(ForegroundInfo(process_name="python.exe", is_own_process=True,
                                      covers_monitor=True, shell_fullscreen=True))
        self.assertFalse(ctx.suppress)

    def test_desktop_shell_never_suppressed(self):
        ctx = evaluate(ForegroundInfo(process_name="explorer.exe", window_class="Progman",
                                      covers_monitor=True))
        self.assertFalse(ctx.suppress)


class _StubProbe:
    def __init__(self, info):
        self.info = info
        self.reads = 0
        self.fail = False

    def read(self):
        self.reads += 1
        if self.fail:
            raise OSError("probe failed")
        return self.info


class ContextMonitorTests(unittest.TestCase):
    def setUp(self):
        self.probe = _StubProbe(ForegroundInfo(process_name="code.exe"))
        self.mon = ContextMonitor(probe=self.probe, poll_interval=0.5)

    def test_polls_are_throttled(self):
        self.mon.poll(now=10.0)
        self.mon.poll(now=10.1)
        self.mon.poll(now=10.4)
        self.assertEqual(self.probe.reads, 1)
        self.mon.poll(now=10.5)
        self.assertEqual(self.probe.reads, 2)

    def test_picks_up_change_after_interval(self):
        self.assertFalse(self.mon.poll(now=1.0).suppress)
        self.probe.info = ForegroundInfo(process_name="vlc.exe")
        self.assertFalse(self.mon.poll(now=1.2).suppress)  # cached
        self.assertTrue(self.mon.poll(now=1.6).suppress)

    def test_probe_failure_degrades_to_no_suppression(self):
        self.probe.info = ForegroundInfo(process_name="vlc.exe")
        self.assertTrue(self.mon.poll(now=1.0).suppress)
        self.probe.fail = True
        self.assertFalse(self.mon.poll(now=2.0).suppress)

    def test_no_probe_never_suppresses(self):
        mon = ContextMonitor(probe=None)
        mon._probe = None  # simulate non-Windows / init failure
        self.assertEqual(mon.poll(now=1.0), AppContext())


class EffectSuppressionHandoffTests(unittest.TestCase):
    """AdaptiveEngine._sync_effect_suppression hands display control back correctly."""

    def setUp(self):
        import main
        self.main = main
        self.engine = main.AdaptiveEngine.__new__(main.AdaptiveEngine)
        self.engine._effects_suppressed = False
        self.engine.is_paused = False

        self.restore_b = patch.object(main, "restore_original_brightness").start()
        self.restore_m = patch.object(main, "restore_mouse_speed").start()
        self.invalidate = patch.object(main, "invalidate_brightness_state").start()
        self.addCleanup(patch.stopall)

    def test_entering_suppression_restores_display(self):
        self.engine._sync_effect_suppression(True)
        self.restore_b.assert_called_once()
        self.restore_m.assert_called_once()
        self.invalidate.assert_not_called()

    def test_leaving_suppression_reapplies_state(self):
        self.engine._sync_effect_suppression(True)
        self.engine._sync_effect_suppression(False)
        self.invalidate.assert_called_once()

    def test_no_change_is_noop(self):
        self.engine._sync_effect_suppression(False)
        self.engine._sync_effect_suppression(True)
        self.engine._sync_effect_suppression(True)
        self.assertEqual(self.restore_b.call_count, 1)

    def test_while_paused_tracks_flag_without_touching_display(self):
        self.engine.is_paused = True
        self.engine._sync_effect_suppression(True)
        self.engine._sync_effect_suppression(False)
        self.assertFalse(self.engine._effects_suppressed)
        self.restore_b.assert_not_called()
        self.invalidate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
