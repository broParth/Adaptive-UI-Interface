"""
dashboard_bridge.py — Engine ⇄ Web Dashboard Bridge (engine side)

The web dashboard (webui_app.py, pywebview) runs in its own process:
pywebview and Tk both insist on owning the main thread, and a separate
process also means a dashboard crash can never take the engine down.

    engine process (Tk main loop)            dashboard process (pywebview)
    ───────────────────────────────          ─────────────────────────────
    DashboardHost.push(snapshot)  ──pipe──▶  reader thread → app.update(json)
    DashboardHost.poll()          ◀──pipe──  JS → Api.command(name, args)

Two one-way pipes are used (never two threads on one end of a pipe).
Everything sent is plain JSON-able data built by snapshot_to_dict().

Never block the engine: a Windows pipe send() blocks once ~64 KB is unread,
and the dashboard can stop reading (WebView2 throttling a covered window,
a busy page, a hung process). So the engine's Tk thread only drops messages
into a Mailbox; a sender thread does the blocking send(). The mailbox keeps
just the newest snapshot (older ones are superseded) plus every control
message, so a stalled dashboard costs memory for one snapshot, not a frozen
engine. The dashboard process uses the same Mailbox between its pipe reader
and the thread that hands snapshots to the page.
"""

import collections
import importlib.util
import logging
import multiprocessing
import threading
import time
from dataclasses import asdict

logger = logging.getLogger("AdaptiveUI.DashboardBridge")

PUSH_INTERVAL = 0.2   # seconds between snapshots (~5 Hz)
LOG_LIMIT = 100       # transitions sent to the dashboard


def web_dashboard_available():
    """True if pywebview is installed (WebView2 itself is checked at window creation)."""
    return importlib.util.find_spec("webview") is not None


def _round(value, digits):
    return None if value is None else round(float(value), digits)


def snapshot_to_dict(state, snap, include_log=True):
    """
    Convert a ui_controller.DashboardSnapshot into JSON-able data.

    include_log=False sends log=None ("unchanged") so the ~100-row log isn't
    re-sent five times a second.
    """
    rates = {k: _round(v, 2) for k, v in (snap.rates or {}).items()
             if k in ("clicks_per_sec", "keys_per_sec", "movement_per_sec", "scrolls_per_sec")}

    data = {
        "state": state,
        "paused": bool(snap.paused),
        "state_duration": _round(snap.state_duration, 1),
        "idle_time": _round(snap.idle_time, 1),
        "reason": snap.reason or "",
        "rates": rates,
        "perf": {k: _round(v, 2) for k, v in (snap.perf or {}).items()},
        "transition_count": int(snap.transition_count),
        "log": None,
        "context": None,
        "calibration": None,
        "thresholds": None,
    }

    if include_log:
        data["log"] = [[ts, old, new, _round(held, 1)]
                       for ts, old, new, held in (snap.log_entries or [])[-LOG_LIMIT:]]

    ctx = snap.app_context
    if ctx is not None:
        data["context"] = {
            "app": ctx.process_name or "",
            "suppress": bool(ctx.suppress),
            "reason": ctx.reason or "",
        }

    profile = snap.profile
    if profile is not None:
        from adaptive_profile import CHANNEL_BY_KEY
        channels = []
        for key, c in profile.calibration.items():
            channels.append({
                "key": key,
                "label": c.label,
                "unit": c.unit,
                "typical": _round(c.typical, 2) if c.confidence > 0 else None,
                "reference": CHANNEL_BY_KEY[key].reference,
                "factor": _round(c.factor, 3),
                "confidence": _round(c.confidence, 3),
            })
        data["calibration"] = {
            "confidence": _round(profile.overall_confidence, 3),
            "channels": channels,
        }
        data["thresholds"] = {k: _round(v, 3) for k, v in asdict(profile.thresholds).items()}

    return data


class Mailbox:
    """
    Thread-safe hand-off holding the newest snapshot and queued control messages.

    put_snapshot() replaces any undelivered snapshot. If the replaced one
    carried the log and the new one doesn't (log=None means "unchanged"), the
    log is carried forward so a log update is never lost by coalescing.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._snapshot = None
        self._controls = collections.deque()
        self._stopped = False
        self.superseded = 0  # snapshots replaced before delivery (diagnostics)

    def put_snapshot(self, snapshot):
        with self._cond:
            pending = self._snapshot
            if pending is not None:
                self.superseded += 1
                if snapshot.get("log") is None and pending.get("log") is not None:
                    snapshot = dict(snapshot, log=pending["log"])
            self._snapshot = snapshot
            self._cond.notify()

    def put_control(self, message):
        with self._cond:
            self._controls.append(message)
            self._cond.notify()

    def take(self, timeout=None):
        """
        Wait for work. Returns (controls, snapshot); controls come first so a
        close or focus is never stuck behind data. Returns (None, None) once
        stopped and empty.
        """
        with self._cond:
            if not self._controls and self._snapshot is None and not self._stopped:
                self._cond.wait(timeout)
            if self._stopped and not self._controls and self._snapshot is None:
                return None, None
            controls = list(self._controls)
            self._controls.clear()
            snapshot, self._snapshot = self._snapshot, None
            return controls, snapshot

    def stop(self):
        with self._cond:
            self._stopped = True
            self._cond.notify_all()


def _sender(mailbox, conn, failed):
    """Background thread: deliver mailbox contents over a pipe until stopped."""
    try:
        while True:
            controls, snapshot = mailbox.take()
            if controls is None and snapshot is None:
                return
            for message in controls:
                conn.send(message)
            if snapshot is not None:
                conn.send(("snapshot", snapshot))
    except (BrokenPipeError, EOFError, OSError):
        failed.set()
    finally:
        try:
            conn.close()
        except Exception:
            pass


class DashboardHost:
    """
    Owns the dashboard process from the engine side.

    All methods are called from the engine's Tk thread. Messages from the
    dashboard are ("command", name, args) and ("status", {...}).
    """

    def __init__(self, target=None, mp_context=None, push_interval=PUSH_INTERVAL,
                 clock=time.perf_counter):
        if target is None:
            from webui_app import run_dashboard
            target = run_dashboard
        self._target = target
        self._ctx = mp_context or multiprocessing.get_context("spawn")
        self._interval = push_interval
        self._clock = clock

        self._process = None
        self._from_child = None
        self._mailbox = None
        self._sender_thread = None
        self._send_failed = None
        self._last_push = None
        self._last_log_key = None
        self.visible = False

    # ─── Lifecycle ────────────────────────────────────────────────────────────

    @property
    def running(self):
        return (self._process is not None and self._process.is_alive()
                and not (self._send_failed is not None and self._send_failed.is_set()))

    def open(self, play_intro=False):
        """Start the dashboard, or bring it to the front if already open."""
        if self.running:
            self._mailbox.put_control(("focus",))
            return
        if self._process is not None:
            self._cleanup()
        child_in, to_child = self._ctx.Pipe(duplex=False)
        self._from_child, child_out = self._ctx.Pipe(duplex=False)
        self._process = self._ctx.Process(
            target=self._target,
            args=(child_in, child_out, {"play_intro": bool(play_intro)}),
            name="AdaptiveUI-Dashboard",
            daemon=True,
        )
        self._process.start()
        # The child holds its own ends now
        child_in.close()
        child_out.close()
        self._mailbox = Mailbox()
        self._send_failed = threading.Event()
        self._sender_thread = threading.Thread(
            target=_sender, args=(self._mailbox, to_child, self._send_failed),
            name="dashboard-sender", daemon=True)
        self._sender_thread.start()
        self._last_push = None
        self._last_log_key = None
        self.visible = True
        logger.info("Dashboard process started (pid %s).", self._process.pid)

    def close(self, timeout=2.0):
        """Ask the dashboard to close; terminate it if it doesn't."""
        if self._process is None:
            return
        if self._process.is_alive():
            self._mailbox.put_control(("close",))
            self._process.join(timeout)
            if self._process.is_alive():
                logger.warning("Dashboard did not close in time; terminating.")
                self._process.terminate()
                self._process.join(1.0)
        self._cleanup()

    def _cleanup(self):
        # The sender thread owns and closes the outgoing pipe when it stops.
        if self._mailbox is not None:
            self._mailbox.stop()
        try:
            if self._from_child is not None:
                self._from_child.close()
        except Exception:
            pass
        self._process = None
        self._from_child = None
        self._mailbox = None
        self._sender_thread = None
        self._send_failed = None
        self.visible = False

    # ─── Messaging ────────────────────────────────────────────────────────────

    def push(self, build_snapshot, log_key, now=None):
        """
        Queue a snapshot if one is due; never blocks. build_snapshot(include_log)
        is only called when due, so the engine does no work between pushes.
        log_key changes whenever the log does (e.g. (transition_count, len)).
        """
        if not self.running:
            if self._process is not None:
                self._cleanup()  # child exited (window closed)
            return False
        now = self._clock() if now is None else now
        if self._last_push is not None and now - self._last_push < self._interval:
            return False
        self._last_push = now
        include_log = log_key != self._last_log_key
        if include_log:
            self._last_log_key = log_key
        self._mailbox.put_snapshot(build_snapshot(include_log))
        return True

    def poll(self):
        """Drain messages from the dashboard. Returns a list of commands."""
        commands = []
        if self._from_child is None:
            return commands
        try:
            while self._from_child.poll():
                message = self._from_child.recv()
                kind = message[0]
                if kind == "command":
                    commands.append((message[1], message[2] if len(message) > 2 else None))
                elif kind == "status":
                    status = message[1]
                    self.visible = bool(status.get("visible", self.visible))
                    if status.get("closed"):
                        self.visible = False
        except (EOFError, OSError, BrokenPipeError):
            self._cleanup()
        return commands
