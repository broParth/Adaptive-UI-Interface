"""
Tests for the dashboard fixes:
  - real performance stats (perf_monitor.PerfMonitor) instead of random numbers
  - FSM decision explanations and the uncapped transition counter
  - pure dashboard formatting helpers
  - the dashboard window itself (hidden Tk root): log no longer freezes,
    actions work, FOCUS dims instead of hiding, unchanged widgets aren't redrawn
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import analyzer
from perf_monitor import PerfMonitor
from state_engine import StateEngine, IDLE_THRESHOLD
from ui_controller import (
    DashboardSnapshot,
    format_log_lines,
    format_perf,
)


class _Clock:
    def __init__(self, t=0.0):
        self.t = t

    def __call__(self):
        return self.t


# ═══════════════════════════════════════════════════════════════════════════════
# Real metrics
# ═══════════════════════════════════════════════════════════════════════════════

class NoFakeMetricsTests(unittest.TestCase):
    def test_analyzer_returns_no_simulated_fields(self):
        m = analyzer.compute_metrics(1, 2, 10.0, 0, last_event_time=0.0,
                                     elapsed_sec=0.1, now_perf=1.0)
        for fake in ("neural_latency", "adaptation_response", "system_load",
                     "throughput", "classification_confidence"):
            self.assertNotIn(fake, m)

    def test_analyzer_no_longer_imports_random(self):
        self.assertFalse(hasattr(analyzer, "random"))


class PerfMonitorTests(unittest.TestCase):
    def setUp(self):
        self.wall = _Clock(100.0)
        self.cpu = _Clock(5.0)
        self.mem_calls = 0

        def mem():
            self.mem_calls += 1
            return 42.0

        self.pm = PerfMonitor(clock=self.wall, cpu_clock=self.cpu, memory_probe=mem, cpu_count=4)

    def _cycle(self, interval=0.075, work=0.002, events=0, cpu_used=0.0):
        self.pm.cycle_start()
        self.wall.t += work
        self.cpu.t += cpu_used
        self.pm.cycle_end(events=events)
        self.wall.t += interval - work

    def test_cycle_and_work_times(self):
        for _ in range(50):
            self._cycle(interval=0.075, work=0.002)
        self.assertAlmostEqual(self.pm.cycle_ms, 75.0, delta=0.5)
        self.assertAlmostEqual(self.pm.work_ms, 2.0, delta=0.1)
        self._cycle(work=0.030)
        self.assertAlmostEqual(self.pm.work_max_ms, 30.0, delta=0.1)

    def test_events_per_second_sliding_window(self):
        for _ in range(14):              # ~1.05s of cycles, 3 events each
            self._cycle(events=3)
        self.assertAlmostEqual(self.pm.events_per_sec, 39, delta=3)
        for _ in range(20):              # 1.5s of silence
            self._cycle(events=0)
        self.assertEqual(self.pm.events_per_sec, 0)

    def test_cpu_percent_normalised_to_all_cores(self):
        # 0.5 CPU-seconds per wall-second on a 4-core machine = 12.5%
        for _ in range(30):
            self._cycle(interval=0.1, work=0.01, cpu_used=0.05)
        self.assertAlmostEqual(self.pm.cpu_percent, 12.5, delta=0.5)

    def test_memory_sampled_occasionally(self):
        for _ in range(40):              # 3s of cycles
            self._cycle()
        self.assertEqual(self.pm.memory_mb, 42.0)
        self.assertLessEqual(self.mem_calls, 3)

    def test_failing_memory_probe_disabled_not_fatal(self):
        def broken():
            raise OSError("nope")
        pm = PerfMonitor(clock=self.wall, cpu_clock=self.cpu, memory_probe=broken)
        pm.cycle_start()
        pm.cycle_end()
        self.assertIsNone(pm.memory_mb)
        self.assertIsNone(pm._memory_probe)

    def test_snapshot_before_any_cycle(self):
        snap = PerfMonitor(clock=self.wall, cpu_clock=self.cpu, memory_probe=None).snapshot()
        self.assertIsNone(snap["cycle_ms"])
        self.assertEqual(format_perf(snap)["cycle_ms"], "—")


# ═══════════════════════════════════════════════════════════════════════════════
# Engine explanations and transition counter
# ═══════════════════════════════════════════════════════════════════════════════

class EngineExplanationTests(unittest.TestCase):
    DT = 0.075

    def setUp(self):
        self.engine = StateEngine()
        self.now = 100.0

    def _run(self, seconds, keys=0.0, move=0.0, clicks=0.0, scrolls=0.0, idle=0.0):
        state = None
        for _ in range(int(seconds / self.DT)):
            self.now += self.DT
            state = self.engine.determine_state({
                "elapsed_sec": self.DT, "raw_keys": keys * self.DT, "raw_move": move * self.DT,
                "raw_clicks": clicks * self.DT, "raw_scrolls": scrolls * self.DT,
                "idle_time": idle,
            }, now=self.now)
        return state

    def test_focus_reason_names_typing_rate_and_threshold(self):
        self.assertEqual(self._run(2, keys=3.0), "FOCUS")
        self.assertRegex(self.engine.last_reason, r"typing 3\.\d keys/s ≥ (exit )?\d")

    def test_active_reason_names_deciding_signal(self):
        self.assertEqual(self._run(1.5, move=600), "ACTIVE")
        self.assertIn("mouse", self.engine.last_reason)
        self.assertIn("px/s", self.engine.last_reason)

    def test_assist_reason(self):
        self.assertEqual(self._run(1.5, clicks=6), "ASSIST")
        self.assertIn("clicks/s in place", self.engine.last_reason)

    def test_idle_reason(self):
        self.assertEqual(self._run(0.2, idle=IDLE_THRESHOLD + 2), "IDLE")
        self.assertIn("no input for 12s", self.engine.last_reason)

    def test_browsing_reason(self):
        self.assertEqual(self._run(1.5, move=60), "BROWSING")
        self.assertIn("below ACTIVE and FOCUS", self.engine.last_reason)

    def test_last_rates_are_smoothed_window_rates(self):
        self._run(2, keys=3.0)
        self.assertAlmostEqual(self.engine.last_rates["keys_per_sec"], 3.0, delta=0.15)

    def test_transition_count_keeps_growing_past_log_cap(self):
        # Phases longer than the 1s smoothing window so each one really switches state
        for i in range(130):
            self._run(1.5, move=600 if i % 2 == 0 else 60)
        self.assertEqual(len(self.engine.log), 100)          # log stays capped
        self.assertGreater(self.engine.transition_count, 120)  # count does not

    def test_first_transition_duration_uses_injected_clock(self):
        """Regression: first log entry measured injected `now` against the real clock."""
        engine = StateEngine()  # constructed on the real clock (~hours of uptime)
        engine.determine_state({"elapsed_sec": self.DT, "raw_move": 60 * self.DT, "idle_time": 0.0}, now=5.0)
        held = engine.get_log()[0][3]
        self.assertEqual(engine.get_log()[0][1:3], ("IDLE", "BROWSING"))
        self.assertGreaterEqual(held, 0.0)
        self.assertLess(held, 1.0)

    def test_clear_log_keeps_total(self):
        self._run(1.5, move=600)
        total = self.engine.transition_count
        self.engine.clear_log()
        self.assertEqual(self.engine.get_log(), [])
        self.assertEqual(self.engine.transition_count, total)


# ═══════════════════════════════════════════════════════════════════════════════
# Pure formatting
# ═══════════════════════════════════════════════════════════════════════════════

class FormattingTests(unittest.TestCase):
    def test_format_perf_values(self):
        out = format_perf({"cycle_ms": 75.4, "work_ms": 1.234, "work_max_ms": 12.6,
                           "cpu_percent": 0.84, "memory_mb": 41.6, "events_per_sec": 12.0})
        self.assertEqual(out, {"cycle_ms": "75ms", "work_ms": "1.2 / 13ms", "cpu_percent": "0.8%",
                               "memory_mb": "42 MB", "events_per_sec": "12/s"})

    def test_format_log_lines_limit_and_order(self):
        entries = [(f"10:00:{i:02d}", "BROWSING", "ACTIVE", 1.0) for i in range(60)]
        text = format_log_lines(entries, limit=50)
        lines = text.strip("\n").split("\n")
        self.assertEqual(len(lines), 50)
        self.assertIn("10:00:59", lines[-1])  # newest last
        self.assertIn("held 1.0s", lines[0])


# ═══════════════════════════════════════════════════════════════════════════════
# Dashboard window (hidden)
# ═══════════════════════════════════════════════════════════════════════════════

class DashboardWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import customtkinter as ctk
            cls.root = ctk.CTk()
            cls.root.withdraw()
        except Exception as e:  # no display available
            raise unittest.SkipTest(f"Tk unavailable: {e}")
        from ui_controller import AdaptiveUI
        cls.AdaptiveUI = AdaptiveUI

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        for child in list(self.root.winfo_children()):
            child.destroy()
        self.ui = self.AdaptiveUI(self.root)
        self.t = 1000.0

    def _apply(self, state="BROWSING", **kw):
        self.t += 0.3  # past the number-refresh throttle
        self.ui.apply_state(state, DashboardSnapshot(**kw), now=self.t)

    def _log_text(self):
        return self.ui.log_text.get("1.0", "end")

    def test_log_keeps_updating_after_50_entries(self):
        """Regression: log froze once the engine's last-50 slice was full."""
        entries = [(f"10:00:{i % 60:02d}", "BROWSING", "ACTIVE", 1.0) for i in range(50)]
        self._apply(log_entries=entries, transition_count=50)
        newer = entries[1:] + [("10:01:00", "ACTIVE", "FOCUS", 2.5)]
        self._apply(log_entries=newer, transition_count=51)
        self.assertIn("10:01:00", self._log_text())
        self.assertEqual(self.ui.log_count_label.cget("text"), "51 transitions total")

    def test_clear_log_redraws_empty(self):
        self._apply(log_entries=[("10:00:00", "IDLE", "BROWSING", 0.0)], transition_count=1)
        self._apply(log_entries=[], transition_count=1)
        self.assertEqual(self._log_text().strip(), "")

    def test_buttons_call_callbacks(self):
        calls = []
        self.ui.on_toggle_pause_callback = lambda: calls.append("pause")
        self.ui.on_clear_log_callback = lambda: calls.append("clear")
        self.ui.buttons["pause"].invoke()
        self.ui.buttons["clear_log"].invoke()
        self.assertEqual(calls, ["pause", "clear"])

    def test_pause_button_reflects_state(self):
        self._apply("PAUSED", paused=True)
        self.assertEqual(self.ui.buttons["pause"].cget("text"), "▶ Resume")
        self._apply("BROWSING", paused=False)
        self.assertEqual(self.ui.buttons["pause"].cget("text"), "⏸ Pause")

    def test_copy_log_to_clipboard(self):
        self._apply(log_entries=[("10:00:00", "IDLE", "BROWSING", 0.0)], transition_count=1)
        self.ui.buttons["copy_log"].invoke()
        self.assertIn("IDLE", self.root.clipboard_get())
        self.assertIn("BROWSING", self.root.clipboard_get())

    def test_clear_pad(self):
        self.ui.buttons["clear_pad"].invoke()
        self.assertEqual(self.ui.text_area.get("1.0", "end").strip(), "")

    def test_focus_dims_but_keeps_side_panels(self):
        self._apply("FOCUS")
        self.assertTrue(self.ui.left_panel.grid_info())
        self.assertTrue(self.ui.right_panel.grid_info())

    def test_shows_reason_and_real_perf(self):
        self._apply(reason="typing 3.4 keys/s ≥ 2.0",
                    perf={"cycle_ms": 75.0, "work_ms": 1.0, "work_max_ms": 4.0,
                          "cpu_percent": 0.5, "memory_mb": 40.0, "events_per_sec": 8.0})
        self.assertEqual(self.ui.reason_label.cget("text"), "Why: typing 3.4 keys/s ≥ 2.0")
        self.assertEqual(self.ui.sys_metric_labels["cycle_ms"].cget("text"), "75ms")
        self.assertEqual(self.ui.sys_metric_labels["memory_mb"].cget("text"), "40 MB")

    def test_unchanged_values_are_not_reconfigured(self):
        snap = dict(rates={"keys_per_sec": 1.0}, reason="same")
        self._apply(**snap)
        label = self.ui.metric_labels["keys_per_sec"]
        with patch.object(label, "configure", wraps=label.configure) as spy:
            self._apply(**snap)
            self._apply(**snap)
        spy.assert_not_called()

    def test_numbers_throttled_between_refreshes(self):
        self.ui.apply_state("BROWSING", DashboardSnapshot(rates={"keys_per_sec": 1.0}), now=50.0)
        self.ui.apply_state("BROWSING", DashboardSnapshot(rates={"keys_per_sec": 9.0}), now=50.05)
        self.assertEqual(self.ui.metric_labels["keys_per_sec"].cget("text"), "1.0")
        self.ui.apply_state("BROWSING", DashboardSnapshot(rates={"keys_per_sec": 9.0}), now=50.3)
        self.assertEqual(self.ui.metric_labels["keys_per_sec"].cget("text"), "9.0")

    def test_pad_hint_uses_real_idle_threshold(self):
        self.assertIn(f"{IDLE_THRESHOLD:.0f} seconds", self.ui.text_area.get("1.0", "end"))


if __name__ == "__main__":
    unittest.main()
