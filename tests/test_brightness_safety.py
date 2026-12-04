"""
Regression tests for the brightness bugs found in a real run:

1. Every process that imported system_bridge (including the web dashboard,
   which is spawned by re-importing main.py) captured its own "original"
   brightness and restored it on exit, overwriting the engine's correct
   restore. Importing must now have no side effects; only initialize() takes
   ownership.
2. Each brightness change ran on its own thread, so writes could land out of
   order, and an in-flight write could land after a restore.
3. Ctrl+C skipped the clean shutdown (mouse speed was never restored), and the
   dashboard process died on its own Ctrl+C.

A fake screen_brightness_control records every hardware write; nothing here
touches the real display.
"""

import os
import subprocess
import sys
import textwrap
import threading
import time
import types
import unittest
from unittest.mock import MagicMock, patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import system_bridge as sb


class FakeSBC(types.ModuleType):
    """Stand-in for screen_brightness_control with slow, recorded writes."""

    def __init__(self, current=46, delay=0.0):
        super().__init__("screen_brightness_control")
        self.current = current
        self.delay = delay
        self.writes = []
        self.lock = threading.Lock()

    def get_brightness(self, *a, **k):
        return [self.current]

    def set_brightness(self, level, *a, **k):
        time.sleep(self.delay)
        with self.lock:
            self.writes.append(int(level))
            self.current = int(level)


class BridgeStateMixin:
    """Save/restore system_bridge globals around each test."""

    FIELDS = ("_original_brightness", "_current_applied_brightness", "_restored_once",
              "_brightness_recorded_in_sidecar", "_startup_recovery_failed",
              "_brightness_available", "BRIGHTNESS_STATE_FILE", "_pending_level")

    def setUp(self):
        self._saved = {f: getattr(sb, f) for f in self.FIELDS}
        self.tmpfile = os.path.join(ROOT, "tests", f"_brightness_{os.getpid()}_{id(self)}.json")
        sb.BRIGHTNESS_STATE_FILE = self.tmpfile
        sb._startup_recovery_failed = False

    def tearDown(self):
        sb._cancel_pending_and_wait()
        for f, v in self._saved.items():
            setattr(sb, f, v)
        if os.path.exists(self.tmpfile):
            os.remove(self.tmpfile)

    def use_fake(self, **kw):
        fake = FakeSBC(**kw)
        p = patch.dict(sys.modules, {"screen_brightness_control": fake})
        p.start()
        self.addCleanup(p.stop)
        return fake


# ═══════════════════════════════════════════════════════════════════════════════
# 1. Import has no side effects
# ═══════════════════════════════════════════════════════════════════════════════

PROBE = textwrap.dedent("""
    import sys, types
    sys.path.insert(0, {root!r})
    calls = []
    fake = types.ModuleType("screen_brightness_control")
    fake.get_brightness = lambda *a, **k: (calls.append("GET"), [100])[1]
    fake.set_brightness = lambda level, *a, **k: calls.append(f"SET {{level}}")
    sys.modules["screen_brightness_control"] = fake
    import atexit
    atexit.register(lambda: print("HARDWARE CALLS:", calls, flush=True))
    {body}
""")


def run_probe(body):
    code = PROBE.format(root=ROOT, body=textwrap.dedent(body))
    out = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True,
                         timeout=60, cwd=ROOT)
    return out.stdout + out.stderr


class ImportSideEffectTests(unittest.TestCase):
    def test_importing_system_bridge_touches_nothing(self):
        out = run_probe("import system_bridge")
        self.assertIn("HARDWARE CALLS: []", out)  # no capture at import, no restore at exit

    def test_importing_main_like_the_dashboard_process_touches_nothing(self):
        """The dashboard is spawned by re-importing main.py; that must stay inert."""
        out = run_probe("import main")
        self.assertIn("HARDWARE CALLS: []", out)

    def test_initialize_takes_ownership_and_restores_at_exit(self):
        out = run_probe("""
            import system_bridge as sb
            sb.initialize()
            sb.initialize()            # idempotent
            sb._set_brightness_safe(30)
        """)
        # one capture, the write, then the exit-time restore back to the captured 100
        self.assertIn("HARDWARE CALLS: ['GET', 'SET 30', 'SET 100']", out)


# ═══════════════════════════════════════════════════════════════════════════════
# 2. Writes are ordered; restore always wins
# ═══════════════════════════════════════════════════════════════════════════════

class WriterOrderingTests(BridgeStateMixin, unittest.TestCase):
    def test_newest_request_wins_and_is_last(self):
        fake = self.use_fake(current=46, delay=0.15)
        sb._current_applied_brightness = 46
        sb.set_brightness(100)        # starts a slow write
        time.sleep(0.02)
        sb.set_brightness(80)         # superseded before it is written
        sb.set_brightness(46)         # newest
        deadline = time.time() + 3
        while fake.current != 46 or sb._pending_level is not None:
            if time.time() > deadline:
                break
            time.sleep(0.02)
        time.sleep(0.2)
        self.assertEqual(fake.writes[-1], 46)
        self.assertNotIn(80, fake.writes)  # stale request never written

    def test_restore_waits_for_in_flight_write(self):
        """Regression: a slow ACTIVE 100% write used to land after the pause restore."""
        fake = self.use_fake(current=46, delay=0.3)
        sb._original_brightness = 46
        sb._current_applied_brightness = 46
        sb._restored_once = False
        sb.set_brightness(100)
        time.sleep(0.05)              # write to 100 is now in flight
        sb.restore_original_brightness()
        time.sleep(0.5)               # give any stray write time to land
        self.assertEqual(fake.writes, [100, 46])
        self.assertEqual(fake.current, 46)

    def test_restore_drops_queued_levels(self):
        fake = self.use_fake(current=46, delay=0.2)
        sb._original_brightness = 46
        sb._current_applied_brightness = 46
        sb._restored_once = False
        sb.set_brightness(100)
        time.sleep(0.03)
        sb.set_brightness(30)         # queued behind the in-flight write
        sb.restore_original_brightness()
        time.sleep(0.5)
        self.assertEqual(fake.current, 46)
        self.assertNotIn(30, fake.writes)

    def test_set_brightness_returns_immediately(self):
        self.use_fake(current=46, delay=0.4)
        sb._current_applied_brightness = 46
        start = time.perf_counter()
        sb.set_brightness(100)
        self.assertLess(time.perf_counter() - start, 0.1)

    def test_uninitialized_restore_is_a_no_op(self):
        fake = self.use_fake(current=100)
        sb._original_brightness = None   # what a non-engine process has
        sb._restored_once = False
        sb.restore_original_brightness()
        self.assertEqual(fake.writes, [])


# ═══════════════════════════════════════════════════════════════════════════════
# Brightness rules per state (chosen levels)
# ═══════════════════════════════════════════════════════════════════════════════

class BrightnessRuleTests(unittest.TestCase):
    def setUp(self):
        self._prev = sb._prev_state
        self._orig = sb._original_brightness

    def tearDown(self):
        sb._prev_state = self._prev
        sb._original_brightness = self._orig

    def _apply(self, state):
        sb._prev_state = None
        with patch.object(sb, "set_brightness") as mock_set, \
             patch.object(sb, "apply_mouse_slowdown"), \
             patch.object(sb, "restore_mouse_speed"):
            sb.apply_system_effects(state, state_duration=0.0)
        return mock_set

    def test_levels(self):
        self.assertEqual(sb.BRIGHTNESS_LEVELS, {"IDLE": 30, "FOCUS": 80, "ACTIVE": 70})
        self._apply("IDLE").assert_called_once_with(30)
        self._apply("FOCUS").assert_called_once_with(80)
        self._apply("ACTIVE").assert_called_once_with(70)

    def test_browsing_returns_to_users_setting(self):
        sb._original_brightness = 46
        self._apply("BROWSING").assert_called_once_with(46)

    def test_assist_leaves_brightness_alone(self):
        self._apply("ASSIST").assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════════
# 3. Ctrl+C → clean shutdown; dashboard ignores Ctrl+C
# ═══════════════════════════════════════════════════════════════════════════════

class InterruptTests(unittest.TestCase):
    def _engine(self):
        import main
        e = main.AdaptiveEngine.__new__(main.AdaptiveEngine)
        e.root = MagicMock()
        e.capture = MagicMock()
        e.tray = MagicMock()
        e._update_cycle = MagicMock()
        e._do_exit_app = MagicMock()
        return e

    def test_keyboard_interrupt_from_mainloop_runs_clean_exit(self):
        e = self._engine()
        e.root.mainloop.side_effect = KeyboardInterrupt
        with patch("signal.signal"):
            e.start(open_dashboard=False)
        e._do_exit_app.assert_called_once()

    def test_sigint_handler_schedules_clean_exit(self):
        e = self._engine()
        captured = {}
        with patch("signal.signal", side_effect=lambda sig, h: captured.setdefault("h", h)):
            e._install_interrupt_handler()
        captured["h"](2, None)
        e.root.after.assert_called_once_with(0, e._do_exit_app)

    def test_clean_exit_restores_brightness_and_mouse(self):
        import main
        e = main.AdaptiveEngine.__new__(main.AdaptiveEngine)
        e._shutting_down = False
        e.profile = MagicMock(dirty=False)
        for name in ("webdash", "capture", "tray", "overlays", "root"):
            setattr(e, name, MagicMock())
        with patch.object(main, "restore_original_brightness") as rb, \
             patch.object(main, "restore_mouse_speed") as rm:
            e._do_exit_app()
        rb.assert_called_once()
        rm.assert_called_once()
        e.webdash.close.assert_called_once()

    def test_dashboard_process_ignores_ctrl_c(self):
        import signal
        import webui_app
        with patch("signal.signal") as sig:
            webui_app.ignore_console_interrupts()
        sig.assert_called_once_with(signal.SIGINT, signal.SIG_IGN)


if __name__ == "__main__":
    unittest.main()
