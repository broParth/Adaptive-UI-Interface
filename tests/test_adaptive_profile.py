"""
Tests for per-user adaptive thresholds (adaptive_profile.py) and their effect
on StateEngine classification.
"""

import json
import math
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from adaptive_profile import (
    CHANNEL_BY_KEY,
    DEFAULT_THRESHOLDS,
    FACTOR_MAX,
    FACTOR_MIN,
    MIN_CONFIDENT_SAMPLES,
    RECOMPUTE_EVERY,
    RateHistogram,
    UserProfile,
)
from state_engine import StateEngine, IDLE_THRESHOLD
import state_engine


def _rates(keys=0.0, move=0.0, scroll=0.0, clicks=0.0):
    return {"keys_per_sec": keys, "movement_per_sec": move,
            "scrolls_per_sec": scroll, "clicks_per_sec": clicks}


def _train(profile, n=MIN_CONFIDENT_SAMPLES * 2, **rates):
    for _ in range(n):
        profile.observe(_rates(**rates))
    profile._recompute()


class RateHistogramTests(unittest.TestCase):
    def test_empty_has_no_quantile(self):
        self.assertIsNone(RateHistogram(0.5, 30).quantile(0.5))

    def test_median_close_to_true_value(self):
        h = RateHistogram(0.5, 30)
        for v in [2.0] * 50 + [6.0] * 50 + [4.0] * 101:
            h.add(v)
        self.assertAlmostEqual(h.quantile(0.5), 4.0, delta=4.0 * 0.1)  # within one log bin

    def test_out_of_range_values_clamped(self):
        h = RateHistogram(0.5, 30)
        h.add(1e6)
        h.add(0.0001)
        self.assertEqual(h.weight, 2)

    def test_decay_lets_new_behaviour_take_over(self):
        h = RateHistogram(0.5, 30, half_life=500)
        for _ in range(3000):
            h.add(2.0)
        for _ in range(3000):
            h.add(8.0)
        self.assertGreater(h.quantile(0.5), 6.0)


class ThresholdScalingTests(unittest.TestCase):
    def test_identity_scale_is_defaults(self):
        self.assertEqual(DEFAULT_THRESHOLDS.scaled(), DEFAULT_THRESHOLDS)

    def test_hysteresis_ratios_preserved(self):
        d, s = DEFAULT_THRESHOLDS, DEFAULT_THRESHOLDS.scaled(keys=1.5, move=0.6, scroll=2.0)
        self.assertAlmostEqual(s.focus_entry_keys / s.focus_exit_keys, d.focus_entry_keys / d.focus_exit_keys)
        self.assertAlmostEqual(s.active_entry_move / s.active_exit_move, d.active_entry_move / d.active_exit_move)
        self.assertAlmostEqual(s.active_entry_scrolls / s.active_exit_scrolls,
                               d.active_entry_scrolls / d.active_exit_scrolls)

    def test_clicks_never_scaled(self):
        s = DEFAULT_THRESHOLDS.scaled(keys=2, move=2, scroll=2)
        self.assertEqual(s.active_entry_clicks, DEFAULT_THRESHOLDS.active_entry_clicks)
        self.assertEqual(s.assist_entry_clicks, DEFAULT_THRESHOLDS.assist_entry_clicks)

    def test_legacy_constants_match_defaults(self):
        self.assertEqual(state_engine.FOCUS_ENTRY_KEYS, DEFAULT_THRESHOLDS.focus_entry_keys)
        self.assertEqual(state_engine.ACTIVE_ENTRY_MOVE, DEFAULT_THRESHOLDS.active_entry_move)


class UserProfileLearningTests(unittest.TestCase):
    def test_new_profile_uses_defaults(self):
        p = UserProfile()
        self.assertEqual(p.thresholds, DEFAULT_THRESHOLDS)
        self.assertEqual(p.overall_confidence, 0.0)

    def test_fast_typist_raises_focus_threshold(self):
        p = UserProfile()
        ref = CHANNEL_BY_KEY["keys_per_sec"].reference
        _train(p, keys=ref * 1.5)
        cal = p.calibration["keys_per_sec"]
        self.assertEqual(cal.confidence, 1.0)
        self.assertAlmostEqual(cal.factor, 1.5, delta=0.1)
        self.assertGreater(p.thresholds.focus_entry_keys, DEFAULT_THRESHOLDS.focus_entry_keys * 1.35)

    def test_slow_typist_lowers_focus_threshold(self):
        p = UserProfile()
        _train(p, keys=CHANNEL_BY_KEY["keys_per_sec"].reference * 0.7)
        self.assertLess(p.thresholds.focus_entry_keys, DEFAULT_THRESHOLDS.focus_entry_keys * 0.8)

    def test_factor_is_clamped(self):
        p = UserProfile()
        _train(p, keys=25.0, move=25.0)  # extreme typist; very slow (but in-use) mouse
        self.assertAlmostEqual(p.calibration["keys_per_sec"].factor, FACTOR_MAX)
        self.assertAlmostEqual(p.calibration["movement_per_sec"].factor, FACTOR_MIN, delta=0.01)

    def test_unused_channel_not_sampled(self):
        p = UserProfile()
        _train(p, keys=5.0, move=0.0, scroll=0.0)
        self.assertEqual(p.calibration["movement_per_sec"].confidence, 0.0)
        self.assertEqual(p.calibration["movement_per_sec"].factor, 1.0)
        self.assertEqual(p.thresholds.active_entry_move, DEFAULT_THRESHOLDS.active_entry_move)

    def test_below_in_use_floor_ignored(self):
        p = UserProfile()
        _train(p, keys=0.5)  # window tail after typing stops, not typing speed
        self.assertEqual(p.calibration["keys_per_sec"].confidence, 0.0)

    def test_confidence_phases_factor_in(self):
        p = UserProfile()
        ref = CHANNEL_BY_KEY["keys_per_sec"].reference
        _train(p, n=MIN_CONFIDENT_SAMPLES // 4, keys=ref * 2.0)
        cal = p.calibration["keys_per_sec"]
        self.assertAlmostEqual(cal.confidence, 0.25, delta=0.02)
        # Geometric blend: 2.0 ** 0.25 ≈ 1.19 — moved toward 2.0 but not there
        self.assertAlmostEqual(cal.factor, 2.0 ** cal.confidence, delta=0.05)

    def test_thresholds_refresh_periodically_without_manual_recompute(self):
        p = UserProfile()
        for _ in range(MIN_CONFIDENT_SAMPLES + RECOMPUTE_EVERY):
            p.observe(_rates(keys=8.0))
        self.assertGreater(p.thresholds.focus_entry_keys, DEFAULT_THRESHOLDS.focus_entry_keys)

    def test_reset_returns_to_defaults(self):
        p = UserProfile()
        _train(p, keys=8.0)
        p.reset()
        self.assertEqual(p.thresholds, DEFAULT_THRESHOLDS)
        self.assertTrue(p.dirty)


class UserProfilePersistenceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "sub", "user_profile.json")

    def test_round_trip(self):
        p = UserProfile(self.path)
        _train(p, keys=6.0, move=300.0)
        self.assertTrue(p.save())
        self.assertFalse(p.dirty)
        q = UserProfile.load(self.path)
        self.assertEqual(q.thresholds, p.thresholds)

    def test_missing_file_gives_fresh_profile(self):
        self.assertEqual(UserProfile.load(self.path).thresholds, DEFAULT_THRESHOLDS)

    def test_corrupt_file_gives_fresh_profile(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("{not json")
        p = UserProfile.load(self.path)
        self.assertEqual(p.thresholds, DEFAULT_THRESHOLDS)
        self.assertEqual(p.path, self.path)  # can still save over it

    def test_wrong_version_or_shape_gives_fresh_profile(self):
        os.makedirs(os.path.dirname(self.path))
        for payload in ({"version": 99, "histograms": {}},
                        {"version": 1, "histograms": {"keys_per_sec": [1, 2, 3]}}):
            with open(self.path, "w") as f:
                json.dump(payload, f)
            self.assertEqual(UserProfile.load(self.path).thresholds, DEFAULT_THRESHOLDS)

    def test_saved_file_contains_only_histograms(self):
        p = UserProfile(self.path)
        _train(p, n=50, keys=4.0)
        p.save()
        with open(self.path) as f:
            data = json.load(f)
        self.assertEqual(set(data), {"version", "histograms"})
        self.assertFalse(os.path.exists(self.path + ".tmp"))


class EngineWithProfileTests(unittest.TestCase):
    """The same input classifies differently once the profile has learned the user."""

    DT = 0.075

    def _feed(self, engine, keys_per_sec, seconds, start=100.0, move=0.0):
        now = start
        state = None
        for _ in range(int(seconds / self.DT)):
            now += self.DT
            state = engine.determine_state({
                "elapsed_sec": self.DT,
                "raw_clicks": 0,
                "raw_keys": keys_per_sec * self.DT,
                "raw_move": move * self.DT,
                "raw_scrolls": 0,
                "idle_time": 0.0,
            }, now=now)
        return state, now

    def test_no_profile_behaves_as_before(self):
        engine = StateEngine()
        self.assertIs(engine.thresholds, DEFAULT_THRESHOLDS)
        state, _ = self._feed(engine, keys_per_sec=2.5, seconds=2)
        self.assertEqual(state, "FOCUS")

    def test_casual_typing_not_focus_for_fast_typist(self):
        # Default user: 2.5 keys/s steady typing → FOCUS
        # A learned 7 keys/s typist: 2.5 keys/s is casual (chat, shortcuts) → BROWSING
        profile = UserProfile()
        _train(profile, keys=7.0)
        engine = StateEngine(profile=profile)
        state, _ = self._feed(engine, keys_per_sec=2.5, seconds=2)
        self.assertEqual(state, "BROWSING")
        state, _ = self._feed(engine, keys_per_sec=7.0, seconds=2, start=200.0)
        self.assertEqual(state, "FOCUS")

    def test_slow_typist_reaches_focus(self):
        # 1.6 keys/s never reaches default FOCUS (2.0) but is this user's normal
        profile = UserProfile()
        _train(profile, keys=2.0)
        engine = StateEngine(profile=profile)
        state, _ = self._feed(engine, keys_per_sec=1.6, seconds=2)
        self.assertEqual(state, "FOCUS")
        # Sanity: the un-personalised engine classifies the same input as BROWSING
        self.assertEqual(self._feed(StateEngine(), keys_per_sec=1.6, seconds=2)[0], "BROWSING")

    def test_engine_feeds_profile_while_active_not_idle(self):
        profile = UserProfile()
        engine = StateEngine(profile=profile)
        self._feed(engine, keys_per_sec=4.0, seconds=3)
        self.assertGreater(profile.hist["keys_per_sec"].weight, 0)

        before = profile.hist["keys_per_sec"].weight
        engine.determine_state({"elapsed_sec": self.DT, "raw_clicks": 0, "raw_keys": 0,
                                "raw_move": 0, "raw_scrolls": 0,
                                "idle_time": IDLE_THRESHOLD + 1}, now=500.0)
        self.assertEqual(profile.hist["keys_per_sec"].weight, before)

    def test_idle_threshold_not_personalised(self):
        profile = UserProfile()
        _train(profile, keys=10.0, move=1000.0, scroll=10.0)
        self.assertEqual(IDLE_THRESHOLD, 10.0)
        engine = StateEngine(profile=profile)
        state = engine.determine_state({"elapsed_sec": self.DT, "raw_clicks": 0, "raw_keys": 0,
                                        "raw_move": 0, "raw_scrolls": 0,
                                        "idle_time": IDLE_THRESHOLD}, now=1.0)
        self.assertEqual(state, "IDLE")


if __name__ == "__main__":
    unittest.main()
