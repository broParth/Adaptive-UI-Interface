"""
context_monitor.py — Foreground Application Context

Answers "what is the user looking at right now?" so the engine can stay out of
the way when it should:

  - Full-screen apps (video, games, presentations, F11 browser) → no overlays,
    no brightness / mouse-speed changes. Dimming a movie after 10s without
    input is the main thing this prevents.
  - Media players (even windowed) → same, because watching is not idling.

The FSM keeps running underneath, so the dashboard and tray still show the
true behavioural state; only the *reactions* are suppressed.

Detection (Windows):
  1. SHQueryUserNotificationState — the shell's own "a full-screen app /
     presentation is running" signal (what Windows uses to hold notifications).
  2. Fallback geometry check — foreground window covers its whole monitor and
     is not merely maximized (maximized windows can overhang the monitor by
     their border width when the taskbar auto-hides).

All Win32 access is isolated in _Win32Probe so the policy logic is testable
without a desktop.
"""

import ctypes
import logging
import os
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass

logger = logging.getLogger("AdaptiveUI.Context")

# ─── Configuration ────────────────────────────────────────────────────────────
POLL_INTERVAL = 0.5  # seconds between foreground checks (main loop runs every 75ms)

# Media players: watching ≠ idling, so suppress reactions even when windowed.
MEDIA_APPS = frozenset({
    "vlc.exe",
    "mpc-hc.exe", "mpc-hc64.exe", "mpc-be.exe", "mpc-be64.exe",
    "potplayer.exe", "potplayermini.exe", "potplayermini64.exe",
    "wmplayer.exe", "video.ui.exe", "microsoft.media.player.exe",
    "mpv.exe", "kmplayer.exe",
})

# Shell windows that can be "foreground" and span the monitor but aren't apps.
SHELL_WINDOW_CLASSES = frozenset({"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"})

# SHQueryUserNotificationState results that mean "something is full-screen"
QUNS_BUSY = 2                      # full-screen app running / presentation settings on
QUNS_RUNNING_D3D_FULL_SCREEN = 3   # exclusive-mode Direct3D (games)
QUNS_PRESENTATION_MODE = 4         # PowerPoint slideshow etc.
_FULLSCREEN_QUNS = frozenset({QUNS_BUSY, QUNS_RUNNING_D3D_FULL_SCREEN, QUNS_PRESENTATION_MODE})


@dataclass(frozen=True)
class ForegroundInfo:
    """Raw facts about the foreground window (output of the probe)."""
    process_name: str = ""       # lower-case exe name, e.g. "chrome.exe"
    window_title: str = ""
    window_class: str = ""
    is_own_process: bool = False
    covers_monitor: bool = False  # window rect ⊇ monitor rect
    is_maximized: bool = False
    shell_fullscreen: bool = False  # SHQueryUserNotificationState says full-screen


@dataclass(frozen=True)
class AppContext:
    """Policy decision derived from ForegroundInfo."""
    process_name: str = ""
    window_title: str = ""
    is_fullscreen: bool = False
    is_media: bool = False
    suppress: bool = False  # True → hide overlays and skip OS effects
    reason: str = ""        # human-readable, shown on the dashboard

    @property
    def summary(self):
        app = self.process_name or "unknown"
        return f"{app} — {self.reason}" if self.suppress else app


def is_rect_covering(window_rect, monitor_rect):
    """True if window_rect (l, t, r, b) fully covers monitor_rect."""
    wl, wt, wr, wb = window_rect
    ml, mt, mr, mb = monitor_rect
    return wl <= ml and wt <= mt and wr >= mr and wb >= mb


def evaluate(info):
    """Turn raw foreground facts into a suppression decision. Pure function."""
    if info.is_own_process or info.window_class in SHELL_WINDOW_CLASSES:
        # Our dashboard/overlays, or the desktop itself — never suppress.
        return AppContext(info.process_name, info.window_title, reason="")

    geometric_fullscreen = info.covers_monitor and not info.is_maximized
    is_fullscreen = info.shell_fullscreen or geometric_fullscreen
    is_media = info.process_name in MEDIA_APPS

    if is_fullscreen:
        reason = "full-screen"
    elif is_media:
        reason = "media player"
    else:
        reason = ""

    return AppContext(
        process_name=info.process_name,
        window_title=info.window_title,
        is_fullscreen=is_fullscreen,
        is_media=is_media,
        suppress=bool(reason),
        reason=reason,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Win32 probe
# ═══════════════════════════════════════════════════════════════════════════════

class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _Win32Probe:
    """Reads foreground-window facts via ctypes. Windows only."""

    MONITOR_DEFAULTTONEAREST = 2
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def __init__(self):
        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32
        self.shell32 = ctypes.windll.shell32
        self.own_pid = os.getpid()
        self._name_cache = {}  # pid → exe name (pids are stable for a process's life)

        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.MonitorFromWindow.restype = wintypes.HANDLE
        self.kernel32.OpenProcess.restype = wintypes.HANDLE

    def _process_name(self, pid):
        if pid in self._name_cache:
            return self._name_cache[pid]
        name = ""
        handle = self.kernel32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(len(buf))
                if self.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    name = os.path.basename(buf.value).lower()
            finally:
                self.kernel32.CloseHandle(handle)
        if len(self._name_cache) > 256:
            self._name_cache.clear()
        self._name_cache[pid] = name
        return name

    def _shell_fullscreen(self):
        state = ctypes.c_int(0)
        try:
            if self.shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:  # S_OK
                return state.value in _FULLSCREEN_QUNS
        except Exception:
            pass
        return False

    def read(self):
        hwnd = self.user32.GetForegroundWindow()
        if not hwnd:
            return ForegroundInfo(shell_fullscreen=self._shell_fullscreen())

        pid = wintypes.DWORD(0)
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))

        title = ctypes.create_unicode_buffer(256)
        self.user32.GetWindowTextW(hwnd, title, len(title))
        cls = ctypes.create_unicode_buffer(256)
        self.user32.GetClassNameW(hwnd, cls, len(cls))

        covers = False
        rect = wintypes.RECT()
        mon = self.user32.MonitorFromWindow(hwnd, self.MONITOR_DEFAULTTONEAREST)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if mon and self.user32.GetWindowRect(hwnd, ctypes.byref(rect)) \
                and self.user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
            m = mi.rcMonitor
            covers = is_rect_covering(
                (rect.left, rect.top, rect.right, rect.bottom),
                (m.left, m.top, m.right, m.bottom),
            )

        return ForegroundInfo(
            process_name=self._process_name(pid.value),
            window_title=title.value,
            window_class=cls.value,
            is_own_process=(pid.value == self.own_pid),
            covers_monitor=covers,
            is_maximized=bool(self.user32.IsZoomed(hwnd)),
            shell_fullscreen=self._shell_fullscreen(),
        )


class ContextMonitor:
    """
    Throttled foreground-context reader for the main loop.

    poll() is cheap to call every cycle: it re-probes at most every
    POLL_INTERVAL seconds and otherwise returns the cached AppContext.
    Probe failures degrade to "no suppression" so the engine keeps working.
    """

    def __init__(self, probe=None, poll_interval=POLL_INTERVAL, clock=time.perf_counter):
        if probe is None and sys.platform == "win32":
            try:
                probe = _Win32Probe()
            except Exception as e:
                logger.warning("Foreground detection unavailable: %s", e)
        self._probe = probe
        self._interval = poll_interval
        self._clock = clock
        self._last_poll = None
        self._context = AppContext()

    @property
    def context(self):
        return self._context

    def poll(self, now=None):
        now = self._clock() if now is None else now
        if self._probe is None:
            return self._context
        if self._last_poll is not None and now - self._last_poll < self._interval:
            return self._context
        self._last_poll = now

        try:
            new = evaluate(self._probe.read())
        except Exception as e:
            logger.debug("Foreground probe failed: %s", e)
            new = AppContext()

        if new.suppress != self._context.suppress:
            if new.suppress:
                logger.info("Suppressing adaptive effects: %s", new.summary)
            else:
                logger.info("Resuming adaptive effects (foreground: %s)", new.process_name or "unknown")
        self._context = new
        return new
