"""
main.py — Adaptive UI Engine Orchestrator (System Mode)
Runs as a background system tool with:
  - System tray icon
  - Global overlay windows
  - OS-level effects (brightness, notifications)
  - Dashboard accessible via tray menu

Pipeline: EventCapture → Analyzer → StateEngine → Overlays + OS Effects

Production Fixes:
  - Proper logging via logging module
  - Graceful shutdown: listeners → tray → overlays → root
  - Exception-safe update cycle with logger.exception()
"""

import argparse
import logging
import multiprocessing
import sys
import time
import customtkinter as ctk
from event_capture import EventCapture
from analyzer import compute_metrics
from state_engine import StateEngine
from ui_controller import AdaptiveUI, DashboardSnapshot, format_log_lines
from dashboard_bridge import DashboardHost, snapshot_to_dict, web_dashboard_available
from overlay_manager import OverlayController
from tray_icon import TrayIcon
from context_monitor import ContextMonitor
from adaptive_profile import UserProfile
from perf_monitor import PerfMonitor

PROFILE_SAVE_INTERVAL = 60.0  # seconds between periodic profile saves
import signal

import system_bridge
from system_bridge import (
    apply_system_effects,
    restore_original_brightness,
    restore_mouse_speed,
    invalidate_brightness_state,
)

# ─── Logging Setup ────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("AdaptiveUI.Main")


class AdaptiveEngine:
    """
    Main application controller.
    Runs the FSM loop and coordinates all subsystems.
    """

    def __init__(self):
        logger.info("Initializing Adaptive UI Engine...")

        # Take ownership of brightness / mouse speed in THIS process only.
        # (Never at import time: the dashboard process re-imports this module.)
        system_bridge.initialize()

        # ─── Root Window (hidden by default) ───
        self.root = ctk.CTk()
        self.root.withdraw()  # Start hidden — background mode

        # ─── Output Layer: Dashboard (built but hidden) ───
        self.dashboard = AdaptiveUI(self.root)
        self.dashboard_visible = False  # legacy Tk dashboard (fallback)

        # ─── Output Layer: Web Dashboard (separate process, pywebview) ───
        self.webdash = None
        if web_dashboard_available():
            self.webdash = DashboardHost()
        else:
            logger.info("pywebview not installed; using the built-in Tk dashboard.")
        self._dashboard_opened_once = False
        self.dashboard.on_tray_toggle_callback = self._handle_tray_toggle
        self.dashboard.on_toggle_pause_callback = self._toggle_pause
        self.dashboard.on_clear_log_callback = self._clear_log

        # ─── Output Layer: Global Overlays ───
        self.overlays = OverlayController(self.root)

        # ─── Input Layer ───
        self.capture = EventCapture()

        # ─── Analysis Layer (with per-user adaptive thresholds) ───
        self.profile = UserProfile.load()
        self.engine = StateEngine(profile=self.profile)
        self._last_profile_save = time.perf_counter()
        self.dashboard.on_reset_calibration_callback = self._reset_calibration

        # ─── Context Layer: foreground app / full-screen detection ───
        self.context = ContextMonitor()
        self._effects_suppressed = False

        # ─── System Tray ───
        self.tray = TrayIcon(
            on_open_dashboard=self._toggle_dashboard,
            on_toggle_pause=self._toggle_pause,
            on_exit=self._exit_app,
        )

        # ─── Track state for overlay decisions ───
        self._prev_state = None
        self._shutting_down = False
        self.is_paused = False
        self._last_cycle_time = time.perf_counter()
        self.perf = PerfMonitor()

        logger.info("All subsystems initialized.")

    def start(self, open_dashboard=True):
        """Start all subsystems and enter main loop."""
        # Start input listeners
        self.capture.start()
        logger.info("Input listeners started.")

        # Start system tray icon
        self.tray.start()
        logger.info("System tray icon started.")

        # Reset cycle timer right before entering update cycle
        self._last_cycle_time = time.perf_counter()

        # Start the update cycle (~75ms)
        self._update_cycle()

        # Handle window close → hide to tray (don't exit)
        self.root.protocol("WM_DELETE_WINDOW", self._hide_dashboard)

        if open_dashboard:
            self.root.after(0, self._show_dashboard)

        # Ctrl+C in the terminal → the same clean shutdown as tray "Exit"
        # (restores brightness AND mouse speed, closes the dashboard).
        self._install_interrupt_handler()

        logger.info("Entering main loop.")
        try:
            self.root.mainloop()
        except KeyboardInterrupt:
            # Interrupt raised from inside Tk before our handler could run
            logger.info("Interrupted; shutting down cleanly.")
            self._do_exit_app()

    def _install_interrupt_handler(self):
        def on_sigint(_signum, _frame):
            logger.info("Ctrl+C received; shutting down cleanly.")
            try:
                self.root.after(0, self._do_exit_app)
            except Exception:
                self._do_exit_app()
        try:
            signal.signal(signal.SIGINT, on_sigint)
        except ValueError:
            pass  # not on the main thread (e.g. tests); KeyboardInterrupt fallback still applies

    # ═══════════════════════════════════════════════════════════════════════════
    # 75ms UPDATE CYCLE
    # ═══════════════════════════════════════════════════════════════════════════

    def _update_cycle(self):
        """Core processing loop — runs every ~75ms with true elapsed timing."""
        if self._shutting_down:
            return

        events = 0
        try:
            now = time.perf_counter()
            self.perf.cycle_start(now)
            elapsed_sec = now - self._last_cycle_time
            self._last_cycle_time = now

            # 1. Get raw event data (clears buffer even if paused)
            clicks, keys, move_dist, scrolls, last_time = self.capture.get_and_reset()
            events = clicks + keys + int(round(scrolls))
            instant_click = self.capture.consume_instant_click()
            instant_typing = self.capture.consume_instant_typing()
            instant_scroll = self.capture.consume_instant_scroll()

            if self.is_paused:
                state = "PAUSED"
                metrics = {
                    "clicks_per_sec": 0.0,
                    "keys_per_sec": 0.0,
                    "movement_per_sec": 0.0,
                    "scrolls_per_sec": 0.0,
                    "idle_time": 0.0,
                }
                state_duration = 0.0
            else:
                # 2. Compute metrics using true elapsed time
                metrics = compute_metrics(clicks, keys, move_dist, scrolls, last_time,
                                         instant_click, instant_typing, instant_scroll,
                                         elapsed_sec=elapsed_sec, now_perf=now)

                # 3. Determine FSM state
                state = self.engine.determine_state(metrics, now=now)
                state_duration = self.engine.get_state_duration(now=now)

            # 4. Update tray icon state
            self.tray.update_state(state)

            # 5. Foreground context — full-screen / media apps suppress reactions
            #    (the FSM keeps running so dashboard + tray stay truthful)
            app_context = self.context.poll(now)
            self._sync_effect_suppression(app_context.suppress)

            # 6. Apply System-Level effects (brightness + notifications + mouse speed)
            if not self.is_paused and not self._effects_suppressed:
                apply_system_effects(state, state_duration)

            # 7. Persist learned profile periodically (cheap, atomic, only if changed)
            if now - self._last_profile_save >= PROFILE_SAVE_INTERVAL:
                self._last_profile_save = now
                if self.profile.dirty:
                    self.profile.save()

            # 8. Web dashboard: send data, handle its commands
            web_visible = self._sync_web_dashboard(state, metrics, state_duration, app_context, now)

            # 9. Update UI based on mode
            if self.dashboard_visible:
                self.overlays.hide()
                self.dashboard.apply_state(state, self._dashboard_snapshot(
                    metrics, state_duration, app_context))
            elif web_visible:
                self.overlays.hide()
            else:
                if self.is_paused or self._effects_suppressed:
                    self.overlays.hide()
                else:
                    self.overlays.show_state(state, metrics)

        except Exception:
            logger.exception("Critical runtime failure in update cycle")
        finally:
            self.perf.cycle_end(events=events)
            # 10. Schedule next cycle safely regardless of errors
            if not self._shutting_down:
                self.root.after(75, self._update_cycle)

    # ═══════════════════════════════════════════════════════════════════════════
    # DASHBOARD SHOW/HIDE & PAUSE
    # ═══════════════════════════════════════════════════════════════════════════

    def _toggle_pause(self):
        """Toggle the pause state of the system."""
        self.is_paused = not self.is_paused
        self.tray.set_paused(self.is_paused)
        if self.is_paused:
            logger.info("Monitoring paused by user.")
            restore_original_brightness()  # Relinquish brightness control while paused
        else:
            logger.info("Monitoring resumed by user.")
            # Invalidate the cached previous state so the very next update cycle
            # unconditionally re-applies the current FSM state's brightness target,
            # even if the state name did not change during the pause.
            invalidate_brightness_state()
            
    def _sync_effect_suppression(self, suppress):
        """
        Handle entering/leaving context suppression (full-screen or media app).

        Entering: hand the display back exactly like a manual pause — restore
        original brightness and mouse speed, so a movie that started while we
        had dimmed the screen isn't left dim.
        Leaving: invalidate the cached brightness state so the next cycle
        re-applies the current FSM state's target even if the state is unchanged.
        """
        if suppress == self._effects_suppressed:
            return
        self._effects_suppressed = suppress
        if self.is_paused:
            return  # Pause already relinquished control; resume handles re-apply
        if suppress:
            restore_original_brightness()
            restore_mouse_speed()
        else:
            invalidate_brightness_state()

    def _dashboard_snapshot(self, metrics, state_duration, app_context):
        """Everything the dashboard shows, gathered in one place."""
        paused = self.is_paused
        return DashboardSnapshot(
            # Show the same 1s-smoothed rates the FSM decided on, not the jumpy
            # per-cycle (75ms) rates, so numbers and decisions agree.
            rates=dict(metrics) if paused else dict(self.engine.last_rates),
            idle_time=metrics.get("idle_time", 0.0),
            state_duration=state_duration,
            reason="monitoring paused by user" if paused else self.engine.last_reason,
            log_entries=self.engine.get_log(),
            transition_count=self.engine.transition_count,
            perf=self.perf.snapshot(),
            app_context=app_context,
            profile=self.profile,
            paused=paused,
        )

    def _sync_web_dashboard(self, state, metrics, state_duration, app_context, now):
        """Push a snapshot to the web dashboard and run any commands it sent. Returns visibility."""
        host = self.webdash
        if host is None:
            return False
        for name, _args in host.poll():
            self._handle_dashboard_command(name)
        if not host.running:
            return False
        log_key = (self.engine.transition_count, len(self.engine.log))
        host.push(
            lambda include_log: snapshot_to_dict(
                state, self._dashboard_snapshot(metrics, state_duration, app_context),
                include_log=include_log),
            log_key=log_key,
            now=now,
        )
        return host.visible

    def _handle_dashboard_command(self, name):
        if name == "toggle_pause":
            self._toggle_pause()
        elif name == "clear_log":
            self._clear_log()
        elif name == "copy_log":
            text = format_log_lines(self.engine.get_log(100)).strip("\n")
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        elif name == "reset_calibration":
            self._reset_calibration()
        else:
            logger.warning("Unknown dashboard command: %s", name)

    def _clear_log(self):
        """Dashboard 'Clear log' action."""
        self.engine.clear_log()

    def _reset_calibration(self):
        """Forget the learned profile (dashboard button); thresholds revert to defaults."""
        self.profile.reset()
        self.profile.save()

    def _toggle_dashboard(self):
        """Toggle dashboard visibility (called from tray)."""
        self.root.after(0, self._do_toggle_dashboard)

    def _do_toggle_dashboard(self):
        if self.webdash is not None:
            self._show_dashboard()  # opens, or brings the window forward
            return
        if self.dashboard_visible:
            self._hide_dashboard()
        else:
            self._show_dashboard()

    def _show_dashboard(self):
        """Show the dashboard (web if available, else Tk) and hide overlays."""
        self.overlays.hide()
        if self.webdash is not None:
            try:
                self.webdash.open(play_intro=not self._dashboard_opened_once)
                self._dashboard_opened_once = True
                return
            except Exception:
                logger.exception("Web dashboard failed to start; falling back to Tk dashboard.")
                self.webdash = None
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.dashboard_visible = True

    def _hide_dashboard(self):
        """Hide dashboard back to tray, resume overlays."""
        self.root.withdraw()
        self.dashboard_visible = False

    def _handle_tray_toggle(self, is_enabled):
        """Handle toggle switch for the system tray icon."""
        if is_enabled:
            self.tray.start()
        else:
            self.tray.stop()

    # ═══════════════════════════════════════════════════════════════════════════
    # EXIT — Graceful Shutdown
    # ═══════════════════════════════════════════════════════════════════════════

    def _exit_app(self):
        """Clean shutdown — stop everything."""
        self.root.after(0, self._do_exit_app)

    def _do_exit_app(self):
        """Graceful shutdown sequence: listeners → tray → overlays → root."""
        if self._shutting_down:
            return
        self._shutting_down = True
        logger.info("Shutting down Adaptive UI Engine...")

        try:
            restore_original_brightness()
            restore_mouse_speed()
        except Exception:
            logger.exception("Failed to reset system effects")

        try:
            if self.profile.dirty:
                self.profile.save()
                logger.info("User profile saved.")
        except Exception:
            logger.exception("Failed to save user profile")

        try:
            if self.webdash is not None:
                self.webdash.close()
        except Exception:
            logger.exception("Failed to close web dashboard")

        try:
            self.capture.stop()
            logger.info("Input listeners stopped.")
        except Exception:
            logger.exception("Failed to stop input listeners")

        try:
            self.tray.stop()
            logger.info("Tray icon stopped.")
        except Exception:
            logger.exception("Failed to stop tray icon")

        try:
            self.overlays.destroy()
            logger.info("Overlays destroyed.")
        except Exception:
            logger.exception("Failed to destroy overlays")

        try:
            self.root.quit()
            self.root.destroy()
            logger.info("Root window destroyed. Goodbye.")
        except Exception:
            logger.exception("Failed to destroy root window")


def main():
    multiprocessing.freeze_support()  # the web dashboard runs in a child process
    parser = argparse.ArgumentParser(description="Adaptive UI Engine")
    parser.add_argument("--background", action="store_true",
                        help="start in the tray without opening the dashboard")
    args = parser.parse_args()

    engine = AdaptiveEngine()
    engine.start(open_dashboard=not args.background)


if __name__ == "__main__":
    main()
