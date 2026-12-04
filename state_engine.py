"""
state_engine.py — Cognitive State Engine (FSM)
Finite State Machine that classifies user behavior into 5 states:
  - IDLE: No activity for 10.0+ seconds
  - BROWSING: Normal active computer use (reading, casual mouse movement, occasional clicks, scrolling)
  - FOCUS: Sustained concentrated interaction (typing with minimal pointer/scroll)
  - ACTIVE: High-intensity bursts (rapid mouse translation, click bursts, fast scrolling)
  - ASSIST: Specific interaction struggle / anomaly (e.g. rapid in-place rage clicking)

Phase 1.5 update:
  - IDLE_THRESHOLD increased from 5.0s to 10.0s to accommodate natural pauses
    during reading, thinking, code review, and media consumption.

Production Enhancements:
  - Time-based 1.0s sliding window smoothing (invariant to cycle intervals)
  - History updated on EVERY path before evaluation (no stale history)
  - ASSIST evaluated before generic click fast-paths
  - Explicit numerical entry/exit hysteresis for ACTIVE and FOCUS
  - Multi-state ASSIST exit (re-classifies to appropriate state, not blindly forced to BROWSING)
  - Monotonic time (time.perf_counter) throughout
  - Injectable `now` parameter for deterministic testing without time.sleep()
"""

import time
import logging
from collections import deque

from adaptive_profile import DEFAULT_THRESHOLDS

logger = logging.getLogger("AdaptiveUI.FSM")

# ─── Configurable Hysteresis Thresholds ───────────────────────────────────────
# The defaults live in adaptive_profile.Thresholds. When a UserProfile is
# attached, the engine uses the profile's personalised (scaled) thresholds;
# without one it uses these defaults unchanged. The module-level names below
# are kept as read-only aliases of the defaults for backward compatibility.
_D = DEFAULT_THRESHOLDS

# ACTIVE: High-intensity interaction
ACTIVE_ENTRY_MOVE = _D.active_entry_move          # px/s
ACTIVE_ENTRY_CLICKS = _D.active_entry_clicks      # clicks/s
ACTIVE_ENTRY_SCROLLS = _D.active_entry_scrolls    # scrolls/s

ACTIVE_EXIT_MOVE = _D.active_exit_move            # px/s
ACTIVE_EXIT_CLICKS = _D.active_exit_clicks        # clicks/s
ACTIVE_EXIT_SCROLLS = _D.active_exit_scrolls      # scrolls/s

# FOCUS: Sustained concentrated typing
FOCUS_ENTRY_KEYS = _D.focus_entry_keys            # keys/s (~24+ WPM)
FOCUS_ENTRY_MAX_MOVE = _D.focus_entry_max_move    # px/s (resting hand drift tolerance)
FOCUS_ENTRY_MAX_SCROLL = _D.focus_entry_max_scroll  # scrolls/s

FOCUS_EXIT_KEYS = _D.focus_exit_keys              # keys/s (below ~9 WPM drops out)
FOCUS_EXIT_BREAK_MOVE = _D.focus_exit_break_move  # px/s (deliberate pointer move breaks focus)
FOCUS_EXIT_BREAK_SCROLL = _D.focus_exit_break_scroll  # scrolls/s (deliberate scroll breaks focus)

# ASSIST: Specific interaction anomaly
ASSIST_ENTRY_CLICKS = _D.assist_entry_clicks      # clicks/s
ASSIST_ENTRY_MAX_MOVE = _D.assist_entry_max_move  # px/s (in-place clicking on frozen target)

# IDLE: Absence of interaction
# 10.0s gives a real desktop user enough grace for reading, thinking, watching,
# or reviewing code without triggering the IDLE dim/pause prematurely.
IDLE_THRESHOLD = 10.0           # seconds


class StateEngine:
    """
    Behavior Classification Finite State Machine.
    Classifies user behavior based on sliding-window metrics.
    """

    VALID_STATES = ("IDLE", "BROWSING", "FOCUS", "ACTIVE", "ASSIST")
    STATE_ALIASES = {
        "NORMAL": "BROWSING",
        "ERROR": "ASSIST",
        "ANOMALY": "ASSIST",
    }

    def __init__(self, window_duration=1.0, profile=None):
        """
        Args:
            window_duration: sliding smoothing window, seconds.
            profile: optional adaptive_profile.UserProfile. When given, every
                non-idle cycle's smoothed rates are fed to it and its
                personalised thresholds are used. None → fixed defaults.
        """
        self.window_duration = window_duration
        self.profile = profile
        self.current_state = "IDLE"
        self.state_start_time = time.perf_counter()
        # Re-anchored to the first `now` passed to determine_state(), so callers
        # supplying their own clock (tests, replays) don't get a duration
        # measured against a different clock for the first transition.
        self._clock_anchored = False
        self.log = []  # List of (timestamp_str, old_state, new_state, duration)
        self.transition_count = 0  # Total transitions ever (log itself is capped)

        # Explainability: why the last decision was made, and the smoothed
        # rates it was made on (what the dashboard should display).
        self.last_reason = "starting up"
        self.last_rates = {
            "clicks_per_sec": 0.0,
            "keys_per_sec": 0.0,
            "movement_per_sec": 0.0,
            "scrolls_per_sec": 0.0,
        }

        # Sliding window history: stores (timestamp, clicks, keys, move_dist, scrolls, dt)
        self._history = deque()

        # Hold times (monotonic timestamps)
        self.active_hold_until = 0.0
        self.focus_hold_until = 0.0
        self.assist_hold_until = 0.0

    @property
    def thresholds(self):
        """Thresholds in effect right now (personalised if a profile is attached)."""
        return self.profile.thresholds if self.profile is not None else DEFAULT_THRESHOLDS

    @classmethod
    def normalize_state(cls, state):
        """Map legacy or alternative state names to canonical names."""
        return cls.STATE_ALIASES.get(state, state)

    def _update_window_history(self, metrics, now):
        """
        Record current cycle metrics and prune samples outside the time window.
        Always executed first on every cycle to eliminate stale history bugs.
        """
        dt = metrics.get("elapsed_sec", 0.1)
        if dt <= 0:
            dt = 0.001

        clicks = metrics.get("raw_clicks", metrics.get("clicks_per_sec", 0.0) * dt)
        keys = metrics.get("raw_keys", metrics.get("keys_per_sec", 0.0) * dt)
        move = metrics.get("raw_move", metrics.get("movement_per_sec", 0.0) * dt)
        scrolls = metrics.get("raw_scrolls", metrics.get("scrolls_per_sec", 0.0) * dt)

        self._history.append((now, clicks, keys, move, scrolls, dt))

        # Prune samples older than the sliding window duration
        cutoff = now - self.window_duration
        while self._history and self._history[0][0] < cutoff:
            self._history.popleft()

    def _compute_window_rates(self):
        """
        Compute smoothed rate-per-second across the sliding time window.
        Uses max(total_dt, window_duration) as effective baseline duration
        to prevent single isolated events in a tiny slice from computing false high rates.
        """
        if not self._history:
            return {
                "clicks_per_sec": 0.0,
                "keys_per_sec": 0.0,
                "movement_per_sec": 0.0,
                "scrolls_per_sec": 0.0,
            }

        total_clicks = sum(item[1] for item in self._history)
        total_keys = sum(item[2] for item in self._history)
        total_move = sum(item[3] for item in self._history)
        total_scrolls = sum(item[4] for item in self._history)
        total_dt = sum(item[5] for item in self._history)

        effective_duration = max(total_dt, self.window_duration)

        return {
            "clicks_per_sec": total_clicks / effective_duration,
            "keys_per_sec": total_keys / effective_duration,
            "movement_per_sec": total_move / effective_duration,
            "scrolls_per_sec": total_scrolls / effective_duration,
        }

    def _transition_to(self, target_state, now):
        """Record transition log entry if state changes and update state metadata."""
        target_state = self.normalize_state(target_state)
        prev = self.current_state

        if target_state != prev:
            duration = round(now - self.state_start_time, 1)
            self.log.append((
                time.strftime("%H:%M:%S"),
                prev,
                target_state,
                duration,
            ))
            self.current_state = target_state
            self.state_start_time = now
            self.transition_count += 1

            if len(self.log) > 100:
                self.log = self.log[-100:]

            logger.info("State transition: %s -> %s (held %.1fs)", prev, target_state, duration)

        return self.current_state

    def determine_state(self, metrics, now=None):
        """
        Classify user behavior into one of: IDLE, BROWSING, FOCUS, ACTIVE, ASSIST.

        Args:
            metrics: dict containing rates, raw counts, idle_time, and flags.
            now: Monotonic timestamp (time.perf_counter), injectable for deterministic testing.

        Returns:
            str: The active FSM state.
        """
        if now is None:
            now = time.perf_counter()
        if not self._clock_anchored:
            self.state_start_time = now
            self._clock_anchored = True

        # ─── 1. Update rolling history first on every path ──────────────────
        self._update_window_history(metrics, now)
        smoothed = self._compute_window_rates()
        self.last_rates = smoothed
        r = smoothed  # short alias for reason strings

        idle_time = metrics.get("idle_time", 0.0)

        # ─── 2. IDLE Check (boundary: >= IDLE_THRESHOLD seconds) ────────────
        if idle_time >= IDLE_THRESHOLD:
            self._history.clear()
            self.active_hold_until = 0.0
            self.focus_hold_until = 0.0
            self.assist_hold_until = 0.0
            self.last_reason = f"no input for {idle_time:.0f}s (IDLE after {IDLE_THRESHOLD:.0f}s)"
            return self._transition_to("IDLE", now)

        # ─── 2b. Learn from this cycle, then read the thresholds in effect ──
        # Only non-idle cycles are observed (idle says nothing about the user's
        # typing/mouse/scroll speed). The profile itself ignores channels that
        # aren't in use this cycle.
        if self.profile is not None:
            self.profile.observe(smoothed)
        t = self.thresholds

        # ─── 3. ASSIST Anomaly Evaluation (Priority over ACTIVE bursts) ─────
        # Specific anomaly: rage clicking (rapid clicking in place with no typing)
        if (
            smoothed["clicks_per_sec"] >= t.assist_entry_clicks
            and smoothed["movement_per_sec"] < t.assist_entry_max_move
            and smoothed["keys_per_sec"] == 0.0
        ):
            self.assist_hold_until = now + 1.2
            self.last_reason = (f"{r['clicks_per_sec']:.1f} clicks/s in place "
                                f"(ASSIST at ≥ {t.assist_entry_clicks:g}, no typing)")
            return self._transition_to("ASSIST", now)

        # ─── 4. Hold-time guards ────────────────────────────────────────────
        if self.current_state == "ASSIST":
            if now < self.assist_hold_until:
                self.last_reason = "holding ASSIST briefly after click burst"
                return "ASSIST"
            # Once assist_hold_until expires, fall through to re-classify into ACTIVE, FOCUS, or BROWSING

        if self.current_state == "ACTIVE" and now < self.active_hold_until:
            self.last_reason = "holding ACTIVE (minimum dwell time)"
            return "ACTIVE"

        if self.current_state == "FOCUS" and now < self.focus_hold_until:
            self.last_reason = "holding FOCUS (minimum dwell time)"
            return "FOCUS"

        # ─── 5. High-Intensity ACTIVE Evaluation (with Hysteresis) ──────────
        if self.current_state == "ACTIVE":
            # Exit condition: interaction settles below exit thresholds
            if (
                smoothed["movement_per_sec"] < t.active_exit_move
                and smoothed["clicks_per_sec"] < t.active_exit_clicks
                and smoothed["scrolls_per_sec"] < t.active_exit_scrolls
            ):
                # Dropped out of ACTIVE; continue evaluating FOCUS / BROWSING
                pass
            else:
                self.last_reason = "staying ACTIVE: " + self._first_reason([
                    (r["movement_per_sec"] >= t.active_exit_move,
                     f"mouse {r['movement_per_sec']:.0f} px/s ≥ exit {t.active_exit_move:.0f}"),
                    (r["clicks_per_sec"] >= t.active_exit_clicks,
                     f"clicks {r['clicks_per_sec']:.1f}/s ≥ exit {t.active_exit_clicks:g}"),
                    (r["scrolls_per_sec"] >= t.active_exit_scrolls,
                     f"scroll {r['scrolls_per_sec']:.1f}/s ≥ exit {t.active_exit_scrolls:.1f}"),
                ])
                return "ACTIVE"
        else:
            # Entry condition: high-intensity burst
            if (
                smoothed["movement_per_sec"] >= t.active_entry_move
                or smoothed["clicks_per_sec"] >= t.active_entry_clicks
                or smoothed["scrolls_per_sec"] >= t.active_entry_scrolls
            ):
                self.active_hold_until = now + 0.5
                self.last_reason = self._first_reason([
                    (r["movement_per_sec"] >= t.active_entry_move,
                     f"mouse {r['movement_per_sec']:.0f} px/s ≥ {t.active_entry_move:.0f}"),
                    (r["clicks_per_sec"] >= t.active_entry_clicks,
                     f"clicks {r['clicks_per_sec']:.1f}/s ≥ {t.active_entry_clicks:g}"),
                    (r["scrolls_per_sec"] >= t.active_entry_scrolls,
                     f"scroll {r['scrolls_per_sec']:.1f}/s ≥ {t.active_entry_scrolls:.1f}"),
                ])
                return self._transition_to("ACTIVE", now)

        # ─── 6. Sustained FOCUS Evaluation (with Hysteresis) ────────────────
        if self.current_state == "FOCUS":
            # Exit condition: typing stops or deliberate pointer/scroll movement occurs
            if (
                smoothed["keys_per_sec"] < t.focus_exit_keys
                or smoothed["movement_per_sec"] > t.focus_exit_break_move
                or smoothed["scrolls_per_sec"] >= t.focus_exit_break_scroll
            ):
                # Dropped out of FOCUS; continue evaluating BROWSING
                pass
            else:
                self.last_reason = (f"staying FOCUS: typing {r['keys_per_sec']:.1f} keys/s "
                                    f"≥ exit {t.focus_exit_keys:.1f}")
                return "FOCUS"
        else:
            # Entry condition: sustained typing with calm mouse/scroll
            if (
                smoothed["keys_per_sec"] >= t.focus_entry_keys
                and smoothed["movement_per_sec"] <= t.focus_entry_max_move
                and smoothed["scrolls_per_sec"] < t.focus_entry_max_scroll
            ):
                self.focus_hold_until = now + 0.6
                self.last_reason = (f"typing {r['keys_per_sec']:.1f} keys/s ≥ {t.focus_entry_keys:.1f}, "
                                    f"mouse calm ({r['movement_per_sec']:.0f} ≤ {t.focus_entry_max_move:.0f} px/s)")
                return self._transition_to("FOCUS", now)

        # ─── 7. Default State: BROWSING ─────────────────────────────────────
        # Ordinary computer use: reading, casual cursor movement, occasional clicks, normal scrolling
        self.last_reason = "normal activity, below ACTIVE and FOCUS thresholds"
        return self._transition_to("BROWSING", now)

    @staticmethod
    def _first_reason(candidates):
        """First description whose condition holds (the signal that decided it)."""
        for condition, text in candidates:
            if condition:
                return text
        return candidates[0][1]

    def get_state_duration(self, now=None):
        """How long the system has been in the current state in seconds."""
        current_time = time.perf_counter() if now is None else now
        return round(current_time - self.state_start_time, 1)

    def get_log(self, n=50):
        """Return last n transition entries."""
        return self.log[-n:]

    def clear_log(self):
        """Clear the visible transition log (transition_count keeps the total)."""
        self.log.clear()
