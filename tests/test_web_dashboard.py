"""
Tests for the web dashboard plumbing:
  - snapshot_to_dict: engine data → JSON for the page
  - DashboardHost: throttling, log de-duplication, commands/status, a real
    child process round trip, and recovering when the child exits
  - webui_app.Api: command whitelist and settings validation
  - app_settings persistence
  - AdaptiveEngine command dispatch
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import app_settings
from adaptive_profile import UserProfile
from context_monitor import AppContext
from dashboard_bridge import DashboardHost, Mailbox, _sender, snapshot_to_dict
from ui_controller import DashboardSnapshot


def _snapshot(**kw):
    base = dict(
        rates={"keys_per_sec": 3.14159, "movement_per_sec": 12.0,
               "scrolls_per_sec": 0.0, "clicks_per_sec": 0.5},
        idle_time=0.25, state_duration=12.34, reason="typing 3.1 keys/s ≥ 2.0",
        log_entries=[("10:00:00", "IDLE", "BROWSING", 0.0), ("10:00:05", "BROWSING", "FOCUS", 5.04)],
        transition_count=2,
        perf={"cycle_ms": 75.123, "work_ms": None},
        app_context=AppContext("vlc.exe", "", False, True, True, "media player"),
        profile=UserProfile(),
    )
    base.update(kw)
    return DashboardSnapshot(**base)


class SnapshotToDictTests(unittest.TestCase):
    def test_is_json_serialisable_and_rounded(self):
        data = snapshot_to_dict("FOCUS", _snapshot())
        json.dumps(data)  # must not raise
        self.assertEqual(data["state"], "FOCUS")
        self.assertEqual(data["rates"]["keys_per_sec"], 3.14)
        self.assertEqual(data["perf"]["cycle_ms"], 75.12)
        self.assertIsNone(data["perf"]["work_ms"])
        self.assertEqual(data["log"][-1], ["10:00:05", "BROWSING", "FOCUS", 5.0])

    def test_log_omitted_when_unchanged(self):
        self.assertIsNone(snapshot_to_dict("FOCUS", _snapshot(), include_log=False)["log"])

    def test_context_and_calibration(self):
        data = snapshot_to_dict("BROWSING", _snapshot())
        self.assertEqual(data["context"], {"app": "vlc.exe", "suppress": True, "reason": "media player"})
        keys = [c["key"] for c in data["calibration"]["channels"]]
        self.assertEqual(keys, ["keys_per_sec", "movement_per_sec", "scrolls_per_sec"])
        self.assertIsNone(data["calibration"]["channels"][0]["typical"])  # nothing learned yet
        self.assertEqual(data["thresholds"]["focus_entry_keys"], 2.0)

    def test_without_profile_or_context(self):
        data = snapshot_to_dict("IDLE", _snapshot(profile=None, app_context=None))
        self.assertIsNone(data["calibration"])
        self.assertIsNone(data["context"])


class _FakeConn:
    """Pipe stand-in. With block set, send() hangs like a full Windows pipe."""

    def __init__(self, incoming=()):
        self.sent = []
        self.incoming = list(incoming)
        self.broken = False
        self.block = threading.Event()   # set → send() blocks until released
        self.release = threading.Event()
        self.closed = False

    def send(self, message):
        if self.block.is_set():
            self.release.wait(10)
        if self.broken:
            raise BrokenPipeError
        self.sent.append(message)

    def poll(self):
        return bool(self.incoming)

    def recv(self):
        return self.incoming.pop(0)

    def close(self):
        self.closed = True


class _AliveProcess:
    alive = True
    pid = 1

    def is_alive(self):
        return self.alive


def _wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class MailboxTests(unittest.TestCase):
    def test_newest_snapshot_wins_and_log_is_carried(self):
        box = Mailbox()
        box.put_snapshot({"n": 1, "log": [["a"]]})
        box.put_snapshot({"n": 2, "log": None})
        box.put_snapshot({"n": 3, "log": None})
        controls, snap = box.take(timeout=0)
        self.assertEqual(controls, [])
        self.assertEqual(snap, {"n": 3, "log": [["a"]]})
        self.assertEqual(box.superseded, 2)

    def test_newer_log_replaces_older_log(self):
        box = Mailbox()
        box.put_snapshot({"n": 1, "log": [["old"]]})
        box.put_snapshot({"n": 2, "log": [["new"]]})
        self.assertEqual(box.take(timeout=0)[1]["log"], [["new"]])

    def test_controls_kept_in_order_and_returned_first(self):
        box = Mailbox()
        box.put_snapshot({"n": 1, "log": None})
        box.put_control(("focus",))
        box.put_control(("close",))
        controls, snap = box.take(timeout=0)
        self.assertEqual(controls, [("focus",), ("close",)])
        self.assertEqual(snap["n"], 1)

    def test_stop_wakes_waiter_and_drains_remaining(self):
        box = Mailbox()
        box.put_control(("close",))
        box.stop()
        self.assertEqual(box.take(timeout=0), ([("close",)], None))
        self.assertEqual(box.take(timeout=0), (None, None))


class DashboardHostUnitTests(unittest.TestCase):
    """DashboardHost with a fake process and fake pipes, but the real sender thread."""

    def setUp(self):
        self.host = DashboardHost(target=lambda *a: None, push_interval=0.2)
        self.to_child = _FakeConn()
        self.host._process = _AliveProcess()
        self.host._from_child = _FakeConn()
        self.host._mailbox = Mailbox()
        self.host._send_failed = threading.Event()
        self.host._sender_thread = threading.Thread(
            target=_sender, args=(self.host._mailbox, self.to_child, self.host._send_failed), daemon=True)
        self.host._sender_thread.start()
        self.addCleanup(self._teardown)
        self.builds = []

    def _teardown(self):
        self.to_child.release.set()
        if self.host._mailbox is not None:
            self.host._mailbox.stop()

    def _build(self, include_log):
        self.builds.append(include_log)
        return {"log": [] if include_log else None, "n": len(self.builds)}

    def test_push_is_throttled_and_lazy(self):
        self.assertTrue(self.host.push(self._build, log_key=(1, 1), now=10.0))
        self.assertFalse(self.host.push(self._build, log_key=(1, 1), now=10.1))
        self.assertTrue(self.host.push(self._build, log_key=(1, 1), now=10.25))
        self.assertEqual(len(self.builds), 2)  # snapshot only built when due

    def test_log_included_only_when_changed(self):
        self.host.push(self._build, log_key=(1, 1), now=1.0)
        self.host.push(self._build, log_key=(1, 1), now=2.0)
        self.host.push(self._build, log_key=(2, 2), now=3.0)
        self.assertEqual(self.builds, [True, False, True])

    def test_snapshots_reach_the_pipe(self):
        self.host.push(self._build, log_key=(1, 1), now=1.0)
        self.assertTrue(_wait_for(lambda: self.to_child.sent))
        self.assertEqual(self.to_child.sent[0][0], "snapshot")

    def test_push_never_blocks_when_dashboard_stops_reading(self):
        """Regression: a full pipe used to block the engine's main loop."""
        self.to_child.block.set()
        start = time.perf_counter()
        for i in range(200):
            self.host.push(self._build, log_key=(i, i), now=float(i))
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 0.5)
        self.assertGreater(self.host._mailbox.superseded, 150)  # stale ones dropped, not queued
        # Once the dashboard reads again, it gets the newest snapshot
        self.to_child.release.set()
        self.assertTrue(_wait_for(lambda: any(m[0] == "snapshot" and m[1]["n"] == 200
                                              for m in self.to_child.sent)))

    def test_poll_returns_commands_and_tracks_visibility(self):
        self.host._from_child.incoming = [
            ("command", "clear_log", None),
            ("status", {"visible": False}),
            ("command", "toggle_pause", None),
        ]
        self.assertEqual(self.host.poll(), [("clear_log", None), ("toggle_pause", None)])
        self.assertFalse(self.host.visible)

    def test_closed_status_hides(self):
        self.host.visible = True
        self.host._from_child.incoming = [("status", {"visible": False, "closed": True})]
        self.host.poll()
        self.assertFalse(self.host.visible)

    def test_broken_pipe_marks_not_running_and_cleans_up(self):
        self.to_child.broken = True
        self.host.push(self._build, log_key=(1, 1), now=5.0)
        self.assertTrue(_wait_for(lambda: not self.host.running))
        self.assertFalse(self.host.push(self._build, log_key=(1, 1), now=6.0))
        self.assertIsNone(self.host._process)
        self.assertTrue(self.to_child.closed)

    def test_exited_child_is_cleaned_up_on_push(self):
        self.host._process.alive = False
        self.assertFalse(self.host.push(self._build, log_key=(1, 1), now=5.0))
        self.assertIsNone(self.host._process)

    def test_open_when_running_focuses(self):
        self.host.open()
        self.assertTrue(_wait_for(lambda: ("focus",) in self.to_child.sent))


class DashboardSideTests(unittest.TestCase):
    """webui_app reader/delivery split: the pipe keeps draining while the page is stalled."""

    def test_reader_drains_while_page_is_stalled(self):
        import webui_app

        class StalledWindow:
            def __init__(self):
                self.calls = []
                self.gate = threading.Event()
                self.destroyed = False

            def evaluate_js(self, script):
                self.calls.append(script)
                self.gate.wait(10)   # WebView2 throttled: the call doesn't return

            def destroy(self):
                self.destroyed = True

        class EnginePipe:
            """Delivers queued messages, then waits (engine alive) until hung up."""
            def __init__(self):
                self.queue = []
                self.lock = threading.Lock()
                self.empty = threading.Event()
                self.hangup = threading.Event()

            def recv(self):
                while True:
                    with self.lock:
                        if self.queue:
                            return self.queue.pop(0)
                    self.empty.set()
                    if self.hangup.wait(0.01):
                        raise EOFError

        box, window, pipe = Mailbox(), StalledWindow(), EnginePipe()
        threading.Thread(target=webui_app._deliver, args=(box, window), daemon=True).start()
        threading.Thread(target=webui_app._reader, args=(pipe, box), daemon=True).start()

        # 1. First snapshot reaches the page, and the page stalls on it
        with pipe.lock:
            pipe.queue.append(("snapshot", {"n": 0, "log": None}))
        self.assertTrue(_wait_for(lambda: len(window.calls) == 1))

        # 2. While stalled, the engine keeps sending; the reader must drain it all
        pipe.empty.clear()
        with pipe.lock:
            pipe.queue.extend(("snapshot", {"n": i, "log": None}) for i in range(1, 500))
        self.assertTrue(_wait_for(lambda: pipe.empty.is_set() and not pipe.queue, timeout=2.0),
                        "reader should drain the pipe while the page is stalled")
        self.assertEqual(len(window.calls), 1)

        # 3. Page recovers: it gets only the newest snapshot, not 499 stale ones
        window.gate.set()
        self.assertTrue(_wait_for(lambda: len(window.calls) == 2))
        self.assertIn('"n":499', window.calls[-1])
        self.assertGreaterEqual(box.superseded, 400)

        # 4. Engine goes away: the window closes
        pipe.hangup.set()
        self.assertTrue(_wait_for(lambda: window.destroyed))


def frozen_dashboard(inbox, outbox, options):
    """A dashboard that starts and then never reads its pipe (hung page / process)."""
    outbox.send(("status", {"visible": True}))
    time.sleep(60)


class FrozenDashboardProcessTests(unittest.TestCase):
    def test_engine_keeps_running_and_close_terminates(self):
        """Regression: a real child that stops reading must not stall push() or close()."""
        host = DashboardHost(target=frozen_dashboard, push_interval=0.0)
        host.open()
        try:
            big = {"log": [["22:12:30", "BROWSING", "FOCUS", 2.3]] * 100, "pad": "x" * 4000}
            start = time.perf_counter()
            for i in range(300):  # ~2.5 MB offered; a blocking send would hang after ~64 KB
                host.push(lambda inc: dict(big, n=i), log_key=(i, i))
            self.assertLess(time.perf_counter() - start, 1.0)
        finally:
            start = time.perf_counter()
            host.close(timeout=1.0)
            self.assertLess(time.perf_counter() - start, 5.0)
        self.assertFalse(host.running)


class ApiTests(unittest.TestCase):
    def setUp(self):
        import webui_app
        self.outbox = _FakeConn()
        self.api = webui_app.Api(self.outbox, {"play_intro": True})

    def test_command_whitelist(self):
        self.assertTrue(self.api.command("clear_log")["ok"])
        self.assertFalse(self.api.command("rm -rf")["ok"])
        self.assertEqual(self.outbox.sent, [("command", "clear_log", None)])

    def test_startup_respects_setting(self):
        with patch.object(app_settings, "load", return_value={"play_intro": False}):
            self.assertFalse(self.api.startup()["play_intro"])
        with patch.object(app_settings, "load", return_value={"play_intro": True}):
            self.assertTrue(self.api.startup()["play_intro"])

    def test_set_setting_rejects_bad_values(self):
        with patch.object(app_settings, "update", side_effect=ValueError("bad")):
            self.assertFalse(self.api.set_setting("play_intro", "yes")["ok"])


class AppSettingsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "x", "settings.json")

    def test_defaults_when_missing(self):
        self.assertEqual(app_settings.load(self.path), app_settings.DEFAULTS)

    def test_update_round_trip(self):
        app_settings.update("play_intro", False, self.path)
        self.assertFalse(app_settings.load(self.path)["play_intro"])

    def test_rejects_unknown_key_and_wrong_type(self):
        with self.assertRaises(ValueError):
            app_settings.update("nope", True, self.path)
        with self.assertRaises(ValueError):
            app_settings.update("play_intro", "false", self.path)

    def test_corrupt_or_mistyped_file_falls_back(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            json.dump({"play_intro": "no", "extra": 1}, f)
        self.assertEqual(app_settings.load(self.path), app_settings.DEFAULTS)
        with open(self.path, "w") as f:
            f.write("{broken")
        self.assertEqual(app_settings.load(self.path), app_settings.DEFAULTS)


class EngineCommandTests(unittest.TestCase):
    def setUp(self):
        import main
        self.engine = main.AdaptiveEngine.__new__(main.AdaptiveEngine)
        self.engine.engine = MagicMock()
        self.engine.engine.get_log.return_value = [("10:00:00", "IDLE", "FOCUS", 1.0)]
        self.engine.root = MagicMock()
        self.engine._toggle_pause = MagicMock()
        self.engine._reset_calibration = MagicMock()

    def test_dispatch(self):
        self.engine._handle_dashboard_command("toggle_pause")
        self.engine._handle_dashboard_command("clear_log")
        self.engine._handle_dashboard_command("reset_calibration")
        self.engine._handle_dashboard_command("copy_log")
        self.engine._toggle_pause.assert_called_once()
        self.engine.engine.clear_log.assert_called_once()
        self.engine._reset_calibration.assert_called_once()
        copied = self.engine.root.clipboard_append.call_args[0][0]
        self.assertIn("IDLE", copied)
        self.assertFalse(copied.endswith("\n"))


if __name__ == "__main__":
    unittest.main()
