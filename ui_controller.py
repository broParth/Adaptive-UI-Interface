"""
ui_controller.py — Context-Aware Adaptive UI Controller (Dashboard)

Layout:
  - Header: title + current state badge and description
  - Left:   Behavior Analyzer — smoothed rates the FSM decided on, the reason
            for the current state, and Personal Calibration (adaptive thresholds)
  - Center: Test Pad — type/click here to see the engine react; real actions
            (Pause, Clear log, Copy log, Clear pad) with keyboard shortcuts
  - Right:  Engine Performance — real measurements (perf_monitor.py), status,
            foreground context, tray toggle
  - Bottom: State Transition Log

Design rules:
  - Every number on screen is measured; nothing is simulated.
  - Widgets are only reconfigured when their content changes; numbers refresh
    at ~5 Hz and theme colours only on state change (main loop runs ~13 Hz).
  - The dashboard never hides its own metrics (FOCUS dims side panels instead
    of removing them; IDLE shows a banner instead of covering the window).
"""

import logging
import time
from dataclasses import dataclass, field

import customtkinter as ctk

from state_engine import IDLE_THRESHOLD

logger = logging.getLogger("AdaptiveUI.Dashboard")

NUMBERS_REFRESH_INTERVAL = 0.2   # seconds (~5 Hz)
LOG_DISPLAY_LIMIT = 50

# ─── Color Palettes per State ──────────────────────────────────────────────────

STATE_THEMES = {
    "ACTIVE": {
        "bg": "#0a1628",
        "accent": "#00d4aa",
        "accent_hover": "#00b894",
        "panel_bg": "#0d2137",
        "panel_border": "#00d4aa",
        "header_bg": "#0d2137",
        "state_color": "#00d4aa",
        "state_glow": "#00ffcc",
        "button_fg": "#000000",
        "label": "⚡ ACTIVE",
        "description": "High-intensity interaction — larger targets and shortcuts shown",
    },
    "FOCUS": {
        "bg": "#0a0a0f",
        "accent": "#7c4dff",
        "accent_hover": "#651fff",
        "panel_bg": "#12111a",
        "panel_border": "#7c4dff",
        "header_bg": "#12111a",
        "state_color": "#7c4dff",
        "state_glow": "#b388ff",
        "button_fg": "#ffffff",
        "label": "🎯 FOCUS",
        "description": "Sustained typing — side panels dimmed for deep work",
    },
    "IDLE": {
        "bg": "#1a1a2e",
        "accent": "#4a4a6a",
        "accent_hover": "#5a5a7a",
        "panel_bg": "#16162a",
        "panel_border": "#2a2a4a",
        "header_bg": "#16162a",
        "state_color": "#6a6a8a",
        "state_glow": "#8a8aaa",
        "button_fg": "#ffffff",
        "label": "💤 IDLE",
        "description": "No input detected — waiting for activity",
    },
    "BROWSING": {
        "bg": "#0a1628",
        "accent": "#00b4d8",
        "accent_hover": "#0096c7",
        "panel_bg": "#0d2137",
        "panel_border": "#00b4d8",
        "header_bg": "#0d2137",
        "state_color": "#00b4d8",
        "state_glow": "#38bdf8",
        "button_fg": "#000000",
        "label": "🌐 BROWSING",
        "description": "Normal interaction — comfortable reading & navigation",
    },
    "ASSIST": {
        "bg": "#241408",
        "accent": "#f59e0b",
        "accent_hover": "#d97706",
        "panel_bg": "#2e1b0c",
        "panel_border": "#f59e0b",
        "header_bg": "#2e1b0c",
        "state_color": "#f59e0b",
        "state_glow": "#fbbf24",
        "button_fg": "#000000",
        "label": "🤝 ASSIST",
        "description": "Repeated in-place clicking — something may not be responding",
    },
    "PAUSED": {
        "bg": "#121212",
        "accent": "#9e9e9e",
        "accent_hover": "#bdbdbd",
        "panel_bg": "#1e1e1e",
        "panel_border": "#424242",
        "header_bg": "#1e1e1e",
        "state_color": "#9e9e9e",
        "state_glow": "#e0e0e0",
        "button_fg": "#000000",
        "label": "⏸ PAUSED",
        "description": "Monitoring is suspended — no effects are applied",
    },
}

# Aliases for backward compatibility with older state names
STATE_THEMES["NORMAL"] = STATE_THEMES["BROWSING"]
STATE_THEMES["ERROR"] = STATE_THEMES["ASSIST"]
STATE_THEMES["ANOMALY"] = STATE_THEMES["ASSIST"]

MUTED_BORDER = "#2a2a35"
MUTED_TEXT = "#5a5a6a"
PERF_COLOR = "#00e5ff"


@dataclass
class DashboardSnapshot:
    """Everything the dashboard displays for one update."""
    rates: dict = field(default_factory=dict)        # smoothed per-second rates
    idle_time: float = 0.0
    state_duration: float = 0.0
    reason: str = ""                                 # why the FSM chose this state
    log_entries: list = field(default_factory=list)  # (time, old, new, held_s)
    transition_count: int = 0                        # total, not capped like the log
    perf: dict = field(default_factory=dict)         # perf_monitor.PerfMonitor.snapshot()
    app_context: object = None                       # context_monitor.AppContext
    profile: object = None                           # adaptive_profile.UserProfile
    paused: bool = False


# ═══════════════════════════════════════════════════════════════════════════════
# Pure formatting helpers (unit-tested without a display)
# ═══════════════════════════════════════════════════════════════════════════════

def _fmt(value, spec, suffix="", missing="—"):
    return missing if value is None else f"{format(value, spec)}{suffix}"


def format_perf(perf):
    """Map a perf snapshot to display strings, keyed like the right-panel rows."""
    work = perf.get("work_ms")
    work_max = perf.get("work_max_ms")
    if work is None:
        work_text = "—"
    elif work_max is None:
        work_text = f"{work:.1f}ms"
    else:
        work_text = f"{work:.1f} / {work_max:.0f}ms"
    return {
        "cycle_ms": _fmt(perf.get("cycle_ms"), ".0f", "ms"),
        "work_ms": work_text,
        "cpu_percent": _fmt(perf.get("cpu_percent"), ".1f", "%"),
        "memory_mb": _fmt(perf.get("memory_mb"), ".0f", " MB"),
        "events_per_sec": _fmt(perf.get("events_per_sec"), ".0f", "/s", missing="0/s"),
    }


def format_log_lines(entries, limit=LOG_DISPLAY_LIMIT):
    """Render transition log entries (newest last)."""
    return "".join(
        f"  [{ts}]  {old:>8s}  →  {new:<8s}  (held {held:.1f}s)\n"
        for ts, old, new, held in entries[-limit:]
    )


def format_calibration(profile):
    """
    Build (status, detail) text for the calibration panel.
    Detail shows, per channel: applied factor, learned typical rate, and the
    key threshold it produces — so the adaptation is explainable.
    """
    cal = profile.calibration
    t = profile.thresholds
    rows = [
        ("keys_per_sec", "FOCUS ≥", t.focus_entry_keys, "{:.1f}", "{:.1f}"),
        ("movement_per_sec", "ACTIVE ≥", t.active_entry_move, "{:.0f}", "{:.0f}"),
        ("scrolls_per_sec", "ACTIVE ≥", t.active_entry_scrolls, "{:.1f}", "{:.1f}"),
    ]
    lines = []
    for key, rule, threshold, typ_fmt, thr_fmt in rows:
        c = cal[key]
        typical = typ_fmt.format(c.typical) if c.confidence > 0 else "—"
        lines.append(f"{c.label:<7}×{c.factor:.2f}  {c.confidence * 100:>3.0f}%")
        lines.append(f"  you {typical} {c.unit} → {rule} {thr_fmt.format(threshold)}")
    detail = "\n".join(lines)

    conf = profile.overall_confidence
    status = "Calibrated to you" if conf >= 1.0 else f"Learning your baseline… {conf * 100:.0f}%"
    return status, detail


class AdaptiveUI:
    """The dashboard window. main.py calls apply_state(state, snapshot) each cycle."""

    PAD_HINT = (
        "This is a test pad — try it while watching the state badge:\n\n"
        "  • Type steadily here                → FOCUS\n"
        "  • Move the mouse fast / click a lot → ACTIVE\n"
        "  • Click rapidly in one spot         → ASSIST\n"
        f"  • Stop all input for {IDLE_THRESHOLD:.0f} seconds     → IDLE\n"
    )

    def __init__(self, root):
        self.root = root
        self.root.title("Adaptive UI Engine — Context-Aware Interface System")
        self._place_window()

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        # Callbacks wired by main.py
        self.on_tray_toggle_callback = None
        self.on_toggle_pause_callback = None
        self.on_clear_log_callback = None
        self.on_reset_calibration_callback = None

        # Change-tracking caches (avoid reconfiguring unchanged widgets)
        self._current_state = None
        self._widget_cache = {}
        self._last_numbers_at = 0.0
        self._log_key = None
        self._last_log_text = ""
        self._paused = None

        # Log is packed before the main area (anchored to the bottom) so the
        # pack geometry manager reserves its height first.
        self._build_header()
        self._build_log_panel()
        self._build_main_area()
        self._bind_shortcuts()

    def _place_window(self):
        """Size the window to fit the screen and centre it."""
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = min(1100, sw - 40), min(720, sh - 100)
        x, y = max(0, (sw - w) // 2), max(0, (sh - h) // 2 - 20)
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.minsize(min(900, w), min(600, h))

    # ─── Cached widget setter ─────────────────────────────────────────────────

    def _set(self, widget, **options):
        """configure() only if any option differs from what we last set."""
        key = id(widget)
        cached = self._widget_cache.setdefault(key, {})
        changed = {k: v for k, v in options.items() if cached.get(k) != v}
        if changed:
            widget.configure(**changed)
            cached.update(changed)
        return bool(changed)

    # ═══════════════════════════════════════════════════════════════════════════
    # HEADER
    # ═══════════════════════════════════════════════════════════════════════════

    def _build_header(self):
        self.header_frame = ctk.CTkFrame(self.root, height=80, corner_radius=0)
        self.header_frame.pack(fill="x")
        self.header_frame.pack_propagate(False)

        title_container = ctk.CTkFrame(self.header_frame, fg_color="transparent")
        title_container.pack(side="left", padx=20, pady=10)
        ctk.CTkLabel(
            title_container, text="🧠 Adaptive UI Engine",
            font=ctk.CTkFont(family="Segoe UI", size=22, weight="bold"), text_color="#ffffff",
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_container, text="Context-Aware Interface System",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color="#888888",
        ).pack(anchor="w")

        state_container = ctk.CTkFrame(self.header_frame, fg_color="transparent")
        state_container.pack(side="right", padx=20, pady=10)
        self.state_badge = ctk.CTkLabel(
            state_container, text="💤 IDLE",
            font=ctk.CTkFont(family="Consolas", size=20, weight="bold"), text_color="#4a4a6a",
        )
        self.state_badge.pack(anchor="e")
        self.state_desc = ctk.CTkLabel(
            state_container, text="Initializing system...",
            font=ctk.CTkFont(family="Segoe UI", size=10), text_color="#888888",
            wraplength=380, justify="right",
        )
        self.state_desc.pack(anchor="e")

    # ═══════════════════════════════════════════════════════════════════════════
    # MAIN 3-PANEL AREA
    # ═══════════════════════════════════════════════════════════════════════════

    def _build_main_area(self):
        self.main_frame = ctk.CTkFrame(self.root, fg_color="transparent")
        self.main_frame.pack(fill="both", expand=True, padx=10, pady=5)
        self.main_frame.grid_columnconfigure(0, weight=1)
        self.main_frame.grid_columnconfigure(1, weight=3)
        self.main_frame.grid_columnconfigure(2, weight=1)
        self.main_frame.grid_rowconfigure(0, weight=1)

        self._build_left_panel()
        self._build_center_panel()
        self._build_right_panel()

    def _panel(self, column, title, subtitle):
        panel = ctk.CTkFrame(self.main_frame, corner_radius=12, border_width=1)
        panel.grid(row=0, column=column, sticky="nsew", padx=5, pady=5)
        heading = ctk.CTkLabel(
            panel, text=title,
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"), text_color="#ffffff",
        )
        heading.pack(pady=(12, 0), padx=15, anchor="w")
        ctk.CTkLabel(panel, text=subtitle, font=ctk.CTkFont(size=10),
                     text_color="#777777").pack(padx=15, anchor="w")
        ctk.CTkFrame(panel, height=1, fg_color="#333333").pack(fill="x", padx=15, pady=8)
        return panel, heading

    def _metric_rows(self, parent, rows, value_color):
        labels = {}
        for key, name, default in rows:
            row = ctk.CTkFrame(parent, fg_color="transparent")
            row.pack(fill="x", padx=15, pady=1)
            ctk.CTkLabel(row, text=name, font=ctk.CTkFont(family="Segoe UI", size=11),
                         text_color="#999999", height=20).pack(side="left")
            value = ctk.CTkLabel(row, text=default, height=20, text_color=value_color,
                                 font=ctk.CTkFont(family="Consolas", size=13, weight="bold"))
            value.pack(side="right")
            labels[key] = value
        return labels

    # ─── LEFT: Behavior Analyzer ──────────────────────────────────────────────

    def _build_left_panel(self):
        self.left_panel, self.left_heading = self._panel(
            0, "📊 Behavior Analyzer", "Smoothed rates the FSM decides on")

        self.metric_labels = self._metric_rows(self.left_panel, [
            ("clicks_per_sec", "Clicks / sec", "0.0"),
            ("keys_per_sec", "Keys / sec", "0.0"),
            ("movement_per_sec", "Movement px/s", "0"),
            ("scrolls_per_sec", "Scroll / sec", "0.0"),
            ("idle_time", "Idle Time", "0.0s"),
            ("state_duration", "In State For", "0.0s"),
        ], "#00d4aa")

        ctk.CTkFrame(self.left_panel, height=1, fg_color="#333333").pack(fill="x", padx=15, pady=(8, 6))
        self.fsm_state_label = ctk.CTkLabel(
            self.left_panel, text="FSM State: IDLE",
            font=ctk.CTkFont(family="Consolas", size=12, weight="bold"), text_color="#4a4a6a",
        )
        self.fsm_state_label.pack(padx=15, anchor="w")
        self.reason_label = ctk.CTkLabel(
            self.left_panel, text="Why: —",
            font=ctk.CTkFont(family="Segoe UI", size=10), text_color="#aaaaaa",
            wraplength=180, justify="left", anchor="w",
        )
        self.reason_label.pack(padx=15, pady=(0, 4), anchor="w", fill="x")

        # ─── Personal Calibration (adaptive thresholds) ───
        ctk.CTkFrame(self.left_panel, height=1, fg_color="#333333").pack(fill="x", padx=15, pady=(4, 6))
        cal_header = ctk.CTkFrame(self.left_panel, fg_color="transparent")
        cal_header.pack(fill="x", padx=15)
        ctk.CTkLabel(cal_header, text="🎚 Personal Calibration",
                     font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                     text_color="#ffffff").pack(side="left")
        ctk.CTkButton(cal_header, text="Reset", width=48, height=22,
                      font=ctk.CTkFont(family="Segoe UI", size=10),
                      fg_color="#333333", hover_color="#444444",
                      command=self._on_reset_calibration).pack(side="right")
        self.calibration_status = ctk.CTkLabel(
            self.left_panel, text="Calibrating…",
            font=ctk.CTkFont(family="Segoe UI", size=10), text_color="#888888",
        )
        self.calibration_status.pack(padx=15, anchor="w")
        self.calibration_label = ctk.CTkLabel(
            self.left_panel, text="", font=ctk.CTkFont(family="Consolas", size=10),
            text_color="#999999", justify="left",
        )
        self.calibration_label.pack(padx=15, pady=(2, 12), anchor="w")

    # ─── CENTER: Test Pad ─────────────────────────────────────────────────────

    def _build_center_panel(self):
        self.center_panel, self.workspace_header = self._panel(
            1, "🖥️ Test Pad", "Interact here and watch the engine classify you live")

        self.idle_banner = ctk.CTkLabel(
            self.center_panel,
            text="💤  Idle — move the mouse or press a key to resume",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color="#8a8aaa", fg_color="#22223a", corner_radius=8, height=30,
        )  # packed only while IDLE

        self.text_area = ctk.CTkTextbox(
            self.center_panel, font=ctk.CTkFont(family="Consolas", size=13),
            corner_radius=8, border_width=1, border_color="#333333", wrap="word",
        )
        self.text_area.pack(fill="both", expand=True, padx=15, pady=(0, 10))
        self.text_area.insert("1.0", self.PAD_HINT)

        self.button_frame = ctk.CTkFrame(self.center_panel, fg_color="transparent")
        self.button_frame.pack(fill="x", padx=15, pady=(0, 8))
        self.button_defaults = [
            ("pause", "⏸ Pause", "#00d4aa", "#000000", self._on_toggle_pause),
            ("clear_log", "🧹 Clear Log", "#7c4dff", "#ffffff", self._on_clear_log),
            ("copy_log", "📋 Copy Log", "#ff9800", "#000000", self._on_copy_log),
            ("clear_pad", "🔄 Clear Pad", "#78909c", "#ffffff", self._on_clear_pad),
        ]
        self.buttons = {}
        for key, text, color, fg, command in self.button_defaults:
            btn = ctk.CTkButton(
                self.button_frame, text=text, command=command,
                font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
                fg_color=color, text_color=fg, hover_color=color, corner_radius=8, height=36,
            )
            btn.pack(side="left", padx=(0, 8), expand=True, fill="x")
            self.buttons[key] = btn

        self.shortcuts_label = ctk.CTkLabel(
            self.center_panel,
            text="⌨  Ctrl+P Pause  |  Ctrl+L Clear log  |  Ctrl+Shift+C Copy log  |  Ctrl+R Clear pad",
            font=ctk.CTkFont(family="Consolas", size=10), text_color="#00d4aa",
        )  # shown in ACTIVE
        self.status_message = ctk.CTkLabel(
            self.center_panel, text="", font=ctk.CTkFont(family="Segoe UI", size=10),
            text_color="#888888", height=16,
        )
        self.status_message.pack(padx=15, pady=(0, 8), anchor="w")
        self._status_after = None

    def _bind_shortcuts(self):
        for sequence, handler in (
            ("<Control-p>", self._on_toggle_pause),
            ("<Control-l>", self._on_clear_log),
            ("<Control-C>", self._on_copy_log),   # uppercase C = Ctrl+Shift+C
            ("<Control-r>", self._on_clear_pad),
        ):
            self.root.bind(sequence, lambda _e, h=handler: (h(), "break")[1])

    # ─── RIGHT: Engine Performance ────────────────────────────────────────────

    def _build_right_panel(self):
        self.right_panel, self.right_heading = self._panel(
            2, "📈 Engine Performance", "Measured from this process")

        self.sys_metric_labels = self._metric_rows(self.right_panel, [
            ("cycle_ms", "Update Cycle", "—"),
            ("work_ms", "Work avg / max", "—"),
            ("cpu_percent", "CPU (process)", "—"),
            ("memory_mb", "Memory", "—"),
            ("events_per_sec", "Input Events", "0/s"),
        ], PERF_COLOR)

        ctk.CTkFrame(self.right_panel, height=1, fg_color="#333333").pack(fill="x", padx=15, pady=(10, 8))
        status_font = ctk.CTkFont(family="Consolas", size=11)
        self.monitoring_status = ctk.CTkLabel(self.right_panel, text="● Monitoring: On",
                                              font=status_font, text_color="#00d4aa")
        self.monitoring_status.pack(padx=15, anchor="w", pady=2)
        self.transitions_status = ctk.CTkLabel(self.right_panel, text="● Transitions: 0",
                                               font=status_font, text_color="#00d4aa")
        self.transitions_status.pack(padx=15, anchor="w", pady=2)
        self.context_status = ctk.CTkLabel(self.right_panel, text="● Context: —",
                                           font=status_font, text_color="#00d4aa",
                                           wraplength=200, justify="left")
        self.context_status.pack(padx=15, anchor="w", pady=(2, 10))

        self.tray_toggle = ctk.CTkSwitch(self.right_panel, text="Tray Icon",
                                         font=ctk.CTkFont(family="Segoe UI", size=11),
                                         command=self._on_tray_toggle)
        self.tray_toggle.select()
        self.tray_toggle.pack(padx=15, anchor="w", pady=(5, 12))

    # ═══════════════════════════════════════════════════════════════════════════
    # BOTTOM: State Transition Log
    # ═══════════════════════════════════════════════════════════════════════════

    def _build_log_panel(self):
        self.log_frame = ctk.CTkFrame(self.root, corner_radius=12, height=120, border_width=1)
        self.log_frame.pack(side="bottom", fill="x", padx=15, pady=(0, 10))
        self.log_frame.pack_propagate(False)

        log_header = ctk.CTkFrame(self.log_frame, fg_color="transparent")
        log_header.pack(fill="x", padx=15, pady=(8, 4))
        ctk.CTkLabel(log_header, text="📝 State Transition Log",
                     font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
                     text_color="#ffffff").pack(side="left")
        self.log_count_label = ctk.CTkLabel(log_header, text="0 transitions",
                                            font=ctk.CTkFont(family="Consolas", size=10),
                                            text_color="#777777")
        self.log_count_label.pack(side="right")

        self.log_text = ctk.CTkTextbox(self.log_frame, font=ctk.CTkFont(family="Consolas", size=11),
                                       corner_radius=8, border_width=0, state="disabled",
                                       wrap="none", activate_scrollbars=True)
        self.log_text.pack(fill="both", expand=True, padx=15, pady=(0, 8))

    # ═══════════════════════════════════════════════════════════════════════════
    # ACTIONS
    # ═══════════════════════════════════════════════════════════════════════════

    def _flash(self, message):
        """Show a short confirmation under the buttons for 2.5s."""
        self.status_message.configure(text=message)
        if self._status_after is not None:
            self.root.after_cancel(self._status_after)
        self._status_after = self.root.after(2500, lambda: self.status_message.configure(text=""))

    def _on_toggle_pause(self):
        if self.on_toggle_pause_callback:
            self.on_toggle_pause_callback()

    def _on_clear_log(self):
        if self.on_clear_log_callback:
            self.on_clear_log_callback()
            self._flash("Log cleared (total transition count kept).")

    def _on_copy_log(self):
        text = self._last_log_text.strip("\n")
        if not text:
            self._flash("Log is empty — nothing to copy.")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._flash(f"Copied {text.count(chr(10)) + 1} log lines to the clipboard.")

    def _on_clear_pad(self):
        self.text_area.delete("1.0", "end")
        self.text_area.focus_set()

    def _on_reset_calibration(self):
        if self.on_reset_calibration_callback:
            self.on_reset_calibration_callback()
            self._flash("Calibration reset — thresholds back to defaults.")

    def _on_tray_toggle(self):
        if self.on_tray_toggle_callback:
            self.on_tray_toggle_callback(self.tray_toggle.get() == 1)

    # ═══════════════════════════════════════════════════════════════════════════
    # STATE APPLICATION
    # ═══════════════════════════════════════════════════════════════════════════

    def apply_state(self, state, snapshot, now=None):
        """Update the dashboard. Called every main-loop cycle (~75ms)."""
        now = time.perf_counter() if now is None else now
        theme = STATE_THEMES[state]

        state_changed = state != self._current_state
        if state_changed:
            self._apply_theme(state, theme)
            self._current_state = state

        if snapshot.paused != self._paused:
            self._paused = snapshot.paused
            self._set(self.buttons["pause"],
                      text="▶ Resume" if snapshot.paused else "⏸ Pause")
            self._set(self.monitoring_status,
                      text="● Monitoring: Paused" if snapshot.paused else "● Monitoring: On",
                      text_color="#9e9e9e" if snapshot.paused else "#00d4aa")

        # Numbers at ~5 Hz (and immediately on a state change)
        if state_changed or now - self._last_numbers_at >= NUMBERS_REFRESH_INTERVAL:
            self._last_numbers_at = now
            self._update_numbers(state, theme, snapshot)

        self._update_log(snapshot.log_entries, snapshot.transition_count)
        if snapshot.app_context is not None:
            self._update_context_status(snapshot.app_context)
        if snapshot.profile is not None:
            self._update_calibration(snapshot.profile)

    def _update_numbers(self, state, theme, snap):
        accent = theme["accent"] if state not in ("IDLE", "PAUSED") else theme["state_glow"]
        r = snap.rates
        values = {
            "clicks_per_sec": f"{r.get('clicks_per_sec', 0.0):.1f}",
            "keys_per_sec": f"{r.get('keys_per_sec', 0.0):.1f}",
            "movement_per_sec": f"{r.get('movement_per_sec', 0.0):.0f}",
            "scrolls_per_sec": f"{r.get('scrolls_per_sec', 0.0):.1f}",
            "idle_time": f"{snap.idle_time:.1f}s",
            "state_duration": f"{snap.state_duration:.1f}s",
        }
        for key, text in values.items():
            self._set(self.metric_labels[key], text=text, text_color=accent)

        for key, text in format_perf(snap.perf).items():
            self._set(self.sys_metric_labels[key], text=text)

        self._set(self.reason_label, text=f"Why: {snap.reason}" if snap.reason else "Why: —")

    def _apply_theme(self, state, theme):
        """Colours and layout for a state (runs only when the state changes)."""
        self._set(self.header_frame, fg_color=theme["header_bg"])
        self._set(self.state_badge, text=theme["label"], text_color=theme["state_glow"])
        self._set(self.state_desc, text=theme["description"])
        self._set(self.fsm_state_label, text=f"FSM State: {state}", text_color=theme["state_color"])
        self._set(self.root, fg_color=theme["bg"])
        for panel in (self.left_panel, self.center_panel, self.right_panel, self.log_frame):
            self._set(panel, fg_color=theme["panel_bg"], border_color=theme["panel_border"])
        self._set(self.text_area, border_color=theme["panel_border"])

        # Reset per-state extras
        self.shortcuts_label.pack_forget()
        self.idle_banner.pack_forget()
        for panel_heading in (self.left_heading, self.right_heading):
            self._set(panel_heading, text_color="#ffffff")
        self._set(self.workspace_header, text="🖥️ Test Pad")

        button_height = 36
        if state == "ACTIVE":
            button_height = 44
            self.shortcuts_label.pack(before=self.status_message, fill="x", padx=15, pady=(0, 4))
        elif state == "FOCUS":
            # Dim, don't hide: the metrics stay readable
            for panel in (self.left_panel, self.right_panel):
                self._set(panel, border_color=MUTED_BORDER)
            for panel_heading in (self.left_heading, self.right_heading):
                self._set(panel_heading, text_color=MUTED_TEXT)
            self._set(self.workspace_header, text="🎯 Test Pad — Focus Mode")
        elif state == "IDLE":
            self.idle_banner.pack(before=self.text_area, fill="x", padx=15, pady=(0, 8))
        elif state == "PAUSED":
            self._set(self.workspace_header, text="⏸ Test Pad — Monitoring Paused")

        dim = state in ("IDLE", "PAUSED")
        for key, _text, color, fg, _cmd in self.button_defaults:
            if dim:
                bg, text_color = "#2f2f3a", "#9a9aaa"
            else:
                bg, text_color = theme["accent"], theme["button_fg"]
            if key == "pause" and state == "PAUSED":
                bg, text_color = "#00d4aa", "#000000"  # keep Resume prominent
            self._set(self.buttons[key], fg_color=bg, hover_color=theme["accent_hover"],
                      text_color=text_color, height=button_height)

    # ─── Panels that update on their own change detection ────────────────────

    def _update_calibration(self, profile):
        status, detail = format_calibration(profile)
        self._set(self.calibration_status, text=status,
                  text_color="#00d4aa" if status.startswith("Calibrated") else "#888888")
        self._set(self.calibration_label, text=detail)

    def _update_context_status(self, app_context):
        if app_context.suppress:
            text = f"● Context: {app_context.process_name or 'unknown'}\n   effects paused ({app_context.reason})"
            color = "#f59e0b"
        else:
            text = f"● Context: {app_context.process_name or '—'}"
            color = "#00d4aa"
        self._set(self.context_status, text=text, text_color=color)

    def _update_log(self, log_entries, transition_count):
        """
        Redraw the log when it actually changes. Keyed on the total transition
        count (which keeps growing) plus the visible length (which changes on
        Clear) — the old count-of-visible-entries check froze once the engine's
        capped log reached its limit.
        """
        key = (transition_count, len(log_entries))
        if key == self._log_key:
            return
        self._log_key = key

        text = format_log_lines(log_entries)
        self._last_log_text = text
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

        noun = "transition" if transition_count == 1 else "transitions"
        self._set(self.log_count_label, text=f"{transition_count} {noun} total")
        self._set(self.transitions_status, text=f"● Transitions: {transition_count}")
