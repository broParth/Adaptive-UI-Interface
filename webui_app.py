"""
webui_app.py — Web Dashboard (dashboard process side)

Runs a pywebview window showing web/index.html and relays data:
  - engine → pipe → reader thread → window.evaluate_js("app.update(...)")
  - page JS → window.pywebview.api.<method>() → Api → pipe → engine

Started by dashboard_bridge.DashboardHost in a separate process. Must not
import Tk or anything from the engine side.
"""

import json
import logging
import os
import sys
import threading

import app_settings
from dashboard_bridge import Mailbox

logger = logging.getLogger("AdaptiveUI.WebUI")

WINDOW_TITLE = "Adaptive UI"
BACKGROUND = "#181B20"          # matches --gunmetal so there's no white flash
CAPTION_RGB = (0x18, 0x1B, 0x20)
ALLOWED_COMMANDS = {"toggle_pause", "clear_log", "copy_log", "reset_calibration"}


def resource_path(*parts):
    """Locate bundled files both from source and inside a PyInstaller build."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


class Api:
    """Methods callable from page JS as window.pywebview.api.<name>(...)."""

    def __init__(self, outbox, options):
        self._outbox = outbox
        self._lock = threading.Lock()
        self._options = options

    def _post(self, message):
        with self._lock:
            try:
                self._outbox.send(message)
            except (BrokenPipeError, OSError):
                pass

    def startup(self):
        """Called once by the page: should the intro play?"""
        settings = app_settings.load()
        return {
            "play_intro": bool(self._options.get("play_intro")) and settings["play_intro"],
            "settings": settings,
        }

    def command(self, name, args=None):
        if name not in ALLOWED_COMMANDS:
            return {"ok": False, "error": f"unknown command {name}"}
        self._post(("command", name, args))
        return {"ok": True}

    def set_setting(self, key, value):
        try:
            return {"ok": True, "settings": app_settings.update(key, value)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}


def _style_native_window(window):
    """Windows 11: dark caption matching the app, and the app icon. Best effort."""
    try:
        import ctypes
        hwnd = window.native.Handle.ToInt32()
        dwm = ctypes.windll.dwmapi
        dark = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))  # immersive dark mode
        r, g, b = CAPTION_RGB
        colorref = ctypes.c_int(r | (g << 8) | (b << 16))
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(colorref), ctypes.sizeof(colorref))  # caption color
    except Exception as e:
        logger.debug("Caption styling unavailable: %s", e)
    try:
        icon_path = resource_path("assets", "icon.ico")
        if os.path.exists(icon_path):
            import clr  # noqa: F401  (pythonnet, used by pywebview's WinForms backend)
            from System.Drawing import Icon
            window.native.Icon = Icon(icon_path)
    except Exception as e:
        logger.debug("Window icon unavailable: %s", e)


def _reader(inbox, mailbox):
    """
    Drain the engine pipe as fast as messages arrive, into the mailbox.

    Never touches the page: evaluate_js can stall (WebView2 throttles covered
    or minimized windows), and a stalled reader would let the pipe fill and
    block the engine. Ends with a "close" control when the engine says so or
    goes away.
    """
    while True:
        try:
            message = inbox.recv()
        except (EOFError, OSError):
            break  # engine exited
        if message[0] == "snapshot":
            mailbox.put_snapshot(message[1])
        elif message[0] == "close":
            break
        else:
            mailbox.put_control(message)
    mailbox.put_control(("close",))


def _deliver(mailbox, window):
    """Hand the newest snapshot (and controls) to the page, at the page's pace."""
    while True:
        controls, snapshot = mailbox.take()
        if controls is None and snapshot is None:
            return
        for message in controls:
            kind = message[0]
            try:
                if kind == "close":
                    mailbox.stop()
                    window.destroy()
                    return
                if kind == "focus":
                    window.restore()
                    window.show()
                    # Pulse on_top to bring the window forward without pinning it there
                    window.on_top = True
                    window.on_top = False
            except Exception as e:
                logger.debug("Failed to handle %s: %s", kind, e)
        if snapshot is not None:
            try:
                payload = json.dumps(snapshot, separators=(",", ":"))
                window.evaluate_js(f"window.app && window.app.update({payload})")
            except Exception as e:
                logger.debug("Failed to deliver snapshot: %s", e)


def ignore_console_interrupts():
    """
    Ctrl+C in the terminal is delivered to every process attached to it. The
    dashboard must not die on its own: the engine shuts down cleanly and then
    closes it via the pipe (or the pipe breaking ends it).
    """
    import signal
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError):
        pass


def run_dashboard(inbox, outbox, options):
    """Process entry point (see dashboard_bridge.DashboardHost.open)."""
    ignore_console_interrupts()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    import webview

    api = Api(outbox, options)
    window = webview.create_window(
        WINDOW_TITLE,
        url=resource_path("web", "index.html"),
        js_api=api,
        width=1180,
        height=760,
        min_size=(920, 600),
        background_color=BACKGROUND,
    )

    def status(**fields):
        api._post(("status", fields))

    window.events.shown += lambda: _style_native_window(window)
    window.events.minimized += lambda: status(visible=False)
    window.events.restored += lambda: status(visible=True)
    window.events.closed += lambda: status(visible=False, closed=True)

    mailbox = Mailbox()

    def on_start():
        threading.Thread(target=_reader, args=(inbox, mailbox),
                         name="engine-reader", daemon=True).start()
        threading.Thread(target=_deliver, args=(mailbox, window),
                         name="page-delivery", daemon=True).start()

    webview.start(on_start, gui="edgechromium", debug=bool(os.environ.get("ADAPTIVE_UI_DEVTOOLS")))
