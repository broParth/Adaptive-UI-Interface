"""
adaptive_profile.py — Per-User Adaptive Thresholds

The FSM's default thresholds were tuned for one "reference" user. Real users
differ: a 90 WPM typist and a 25 WPM typist, a 4K screen and a 1366x768 laptop
(pixels/second of the same hand motion differ ~3x), a wheel mouse and a
touchpad (very different scroll magnitudes).

This module learns what *this* user's normal looks like and scales the
thresholds to match.

How it works
------------
For each personal channel (typing, mouse movement, scrolling) we keep a
histogram of the 1-second smoothed rate, recorded only while that channel is
actually in use (e.g. typing speed is only sampled while typing). The median of
that histogram is the user's "typical" rate.

    factor = clamp(typical / REFERENCE_TYPICAL, 0.5, 2.0)

Every threshold on that channel — entry AND exit — is multiplied by the same
factor, so hysteresis ratios are preserved. The factor phases in with
confidence (0 → 1 as samples accumulate), so a new user starts exactly on the
defaults and drifts smoothly toward their own profile. Histograms decay
(half-life ≈ HALF_LIFE_SAMPLES) so the profile follows gradual change (new
keyboard, new monitor) without being swung by one unusual session.

Deliberately NOT adapted:
  - Click thresholds: click rates vary little between people, and ASSIST
    (rage-click) should remain an absolute anomaly signal.
  - IDLE timeout: a policy choice, not a behavioural measurement.

Privacy: only rate histograms are stored — no keys, text, positions or apps.
"""

import json
import logging
import math
import os
from dataclasses import dataclass, replace

logger = logging.getLogger("AdaptiveUI.Profile")

# ─── Learning Configuration ───────────────────────────────────────────────────
PROFILE_VERSION = 1
HALF_LIFE_SAMPLES = 20000     # ≈ 25 min of in-use samples at 75ms cycles
MIN_CONFIDENT_SAMPLES = 1500  # ≈ 2 min of in-use samples for full confidence
FACTOR_MIN, FACTOR_MAX = 0.5, 2.0
RECOMPUTE_EVERY = 200         # observations between threshold recomputes
_DECAY_BATCH = 100            # apply decay in batches (cheap)


@dataclass(frozen=True)
class ChannelSpec:
    key: str           # metric name in the smoothed rate dict
    label: str         # shown on dashboard
    unit: str
    in_use_min: float  # only sample when rate >= this (channel actually in use)
    reference: float   # typical in-use rate the default thresholds were tuned for
    lo: float          # histogram range (log-spaced bins)
    hi: float


# Reference typicals are the in-use medians implied by the defaults:
#   typing 3.3 keys/s (~40 WPM) → FOCUS entry 2.0 ≈ 0.6× typical
#   mouse 150 px/s on a ~1080p screen → ACTIVE entry 250 ≈ 1.7× typical
#   scroll 2.0 units/s (wheel notches) → ACTIVE entry 1.5 ≈ 0.75× typical
CHANNELS = (
    ChannelSpec("keys_per_sec", "Typing", "keys/s", 1.0, 3.3, 0.5, 30.0),
    ChannelSpec("movement_per_sec", "Mouse", "px/s", 20.0, 150.0, 5.0, 20000.0),
    ChannelSpec("scrolls_per_sec", "Scroll", "/s", 0.2, 2.0, 0.05, 200.0),
)
CHANNEL_BY_KEY = {c.key: c for c in CHANNELS}


# ═══════════════════════════════════════════════════════════════════════════════
# Thresholds
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Thresholds:
    """Every tunable FSM threshold. Defaults == the original fixed constants."""
    # ACTIVE
    active_entry_move: float = 250.0
    active_entry_clicks: float = 2.5
    active_entry_scrolls: float = 1.5
    active_exit_move: float = 140.0
    active_exit_clicks: float = 1.0
    active_exit_scrolls: float = 0.5
    # FOCUS
    focus_entry_keys: float = 2.0
    focus_entry_max_move: float = 40.0
    focus_entry_max_scroll: float = 0.5
    focus_exit_keys: float = 0.8
    focus_exit_break_move: float = 80.0
    focus_exit_break_scroll: float = 1.0
    # ASSIST
    assist_entry_clicks: float = 4.0
    assist_entry_max_move: float = 30.0

    def scaled(self, keys=1.0, move=1.0, scroll=1.0):
        """Return a copy with each channel's thresholds multiplied by its factor."""
        return replace(
            self,
            active_entry_move=self.active_entry_move * move,
            active_exit_move=self.active_exit_move * move,
            focus_entry_max_move=self.focus_entry_max_move * move,
            focus_exit_break_move=self.focus_exit_break_move * move,
            assist_entry_max_move=self.assist_entry_max_move * move,
            active_entry_scrolls=self.active_entry_scrolls * scroll,
            active_exit_scrolls=self.active_exit_scrolls * scroll,
            focus_entry_max_scroll=self.focus_entry_max_scroll * scroll,
            focus_exit_break_scroll=self.focus_exit_break_scroll * scroll,
            focus_entry_keys=self.focus_entry_keys * keys,
            focus_exit_keys=self.focus_exit_keys * keys,
        )


DEFAULT_THRESHOLDS = Thresholds()


# ═══════════════════════════════════════════════════════════════════════════════
# Rate histogram
# ═══════════════════════════════════════════════════════════════════════════════

class RateHistogram:
    """Log-binned, exponentially-decaying histogram with quantile lookup."""

    BINS = 48

    def __init__(self, lo, hi, half_life=HALF_LIFE_SAMPLES):
        self.lo, self.hi = lo, hi
        self._log_lo = math.log(lo)
        self._log_span = math.log(hi) - self._log_lo
        self.counts = [0.0] * self.BINS
        self._batch_decay = 0.5 ** (_DECAY_BATCH / half_life)
        self._pending = 0

    @property
    def weight(self):
        return sum(self.counts)

    def _bin(self, value):
        value = min(max(value, self.lo), self.hi)
        idx = int((math.log(value) - self._log_lo) / self._log_span * self.BINS)
        return min(idx, self.BINS - 1)

    def add(self, value):
        self.counts[self._bin(value)] += 1.0
        self._pending += 1
        if self._pending >= _DECAY_BATCH:
            self._pending = 0
            d = self._batch_decay
            self.counts = [c * d for c in self.counts]

    def quantile(self, q):
        """Value at quantile q (geometric interpolation inside the bin), or None."""
        total = self.weight
        if total <= 0:
            return None
        target = q * total
        cum = 0.0
        for i, c in enumerate(self.counts):
            if c > 0 and cum + c >= target:
                frac = (target - cum) / c
                edge = self._log_lo + (i + frac) / self.BINS * self._log_span
                return math.exp(edge)
            cum += c
        return self.hi

    def to_list(self):
        return [round(c, 4) for c in self.counts]

    def load_list(self, counts):
        if len(counts) != self.BINS:
            raise ValueError("histogram size mismatch")
        self.counts = [max(0.0, float(c)) for c in counts]


# ═══════════════════════════════════════════════════════════════════════════════
# User profile
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class ChannelCalibration:
    label: str
    unit: str
    typical: float      # learned median in-use rate (None-safe: reference until data)
    factor: float       # applied (confidence-blended, clamped) factor
    confidence: float   # 0..1


def default_profile_path():
    """Per-user location that survives reinstalls and works for the packaged .exe."""
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AdaptiveUIEngine", "user_profile.json")


class UserProfile:
    """Learns the user's typical rates and produces personalised Thresholds."""

    def __init__(self, path=None, base=DEFAULT_THRESHOLDS):
        self.path = path
        self.base = base
        self.hist = {c.key: RateHistogram(c.lo, c.hi) for c in CHANNELS}
        self._since_recompute = 0
        self._thresholds = base
        self._calibration = None
        self.dirty = False
        self._recompute()

    # ─── Learning ─────────────────────────────────────────────────────────────

    def observe(self, rates):
        """Record one cycle's smoothed rates; only in-use channels are sampled."""
        for spec in CHANNELS:
            value = rates.get(spec.key, 0.0)
            if value >= spec.in_use_min:
                self.hist[spec.key].add(value)
                self.dirty = True
        self._since_recompute += 1
        if self._since_recompute >= RECOMPUTE_EVERY:
            self._recompute()

    def _channel(self, spec):
        h = self.hist[spec.key]
        confidence = min(1.0, h.weight / MIN_CONFIDENT_SAMPLES)
        typical = h.quantile(0.5)
        if typical is None:
            return ChannelCalibration(spec.label, spec.unit, spec.reference, 1.0, 0.0)
        raw = min(max(typical / spec.reference, FACTOR_MIN), FACTOR_MAX)
        # Blend in log space: geometric interpolation from 1.0 toward raw
        factor = math.exp(math.log(raw) * confidence)
        return ChannelCalibration(spec.label, spec.unit, typical, factor, confidence)

    def _recompute(self):
        self._since_recompute = 0
        self._calibration = {spec.key: self._channel(spec) for spec in CHANNELS}
        f = {k: c.factor for k, c in self._calibration.items()}
        self._thresholds = self.base.scaled(
            keys=f["keys_per_sec"],
            move=f["movement_per_sec"],
            scroll=f["scrolls_per_sec"],
        )

    @property
    def thresholds(self):
        return self._thresholds

    @property
    def calibration(self):
        """Per-channel learned state, keyed by metric name."""
        return self._calibration

    @property
    def overall_confidence(self):
        return min(c.confidence for c in self._calibration.values())

    def reset(self):
        """Forget everything learned; thresholds return to defaults."""
        self.hist = {c.key: RateHistogram(c.lo, c.hi) for c in CHANNELS}
        self._recompute()
        self.dirty = True
        logger.info("User profile reset to defaults.")

    # ─── Persistence ──────────────────────────────────────────────────────────

    def to_dict(self):
        return {
            "version": PROFILE_VERSION,
            "histograms": {k: h.to_list() for k, h in self.hist.items()},
        }

    def load_dict(self, data):
        if data.get("version") != PROFILE_VERSION:
            raise ValueError(f"unsupported profile version {data.get('version')!r}")
        hists = data.get("histograms", {})
        fresh = {c.key: RateHistogram(c.lo, c.hi) for c in CHANNELS}
        for key, counts in hists.items():
            if key in fresh:
                fresh[key].load_list(counts)
        self.hist = fresh
        self._recompute()

    @classmethod
    def load(cls, path=None):
        """Load from disk; a missing or corrupt file gives a fresh profile."""
        path = path or default_profile_path()
        profile = cls(path)
        if not os.path.exists(path):
            logger.info("No user profile yet — starting calibration on defaults.")
            return profile
        try:
            with open(path, "r", encoding="utf-8") as f:
                profile.load_dict(json.load(f))
            logger.info("Loaded user profile (confidence %.0f%%).", profile.overall_confidence * 100)
        except Exception as e:
            logger.warning("User profile unreadable (%s) — starting fresh.", e)
            profile = cls(path)
        return profile

    def save(self):
        """Atomic write (temp file + replace) so a crash can't corrupt the profile."""
        if not self.path:
            return False
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.to_dict(), f)
            os.replace(tmp, self.path)
            self.dirty = False
            return True
        except Exception as e:
            logger.warning("Failed to save user profile: %s", e)
            return False
