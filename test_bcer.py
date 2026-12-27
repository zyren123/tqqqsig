"""No network calls: BC/ER state boundaries, price replay and payload integration."""
import math
import random
import statistics
import unittest
from contextlib import ExitStack
from datetime import date, timedelta
from unittest.mock import patch

import update_live as paper


def rows(prices):
    return [((date(2009, 1, 1) + timedelta(days=i)).isoformat(), p)
            for i, p in enumerate(prices)]


def sample(n):
    rng = random.Random(91)
    prices = [100.0]
    for i in range(1, n):
        sigma = 0.015 if i % 89 < 12 else 0.003
        prices.append(prices[-1] * (1 + 0.0006 + rng.gauss(0, sigma)))
    return rows(prices)


def reference(data):
    """Independent event-history definition, not a copy of the live cap timer."""
    p = [x[1] for x in data]
    ret = [b/a - 1 for a, b in zip(p, p[1:])]
    history, triggers, exits = [], [], []
    c = True
    for i in range(251, len(p)):
        window = p[i-249:i+1]
        frac = p[i] / max(window)
        c = False if frac < .8 else True if frac > .9 else c
        b = statistics.variance(ret[i-20:i]) < 1.21 * statistics.variance(ret[i-250:i])
        bc = b and c
        segment = p[i-20:i+1]
        movement = sum(abs(y-x) for x, y in zip(segment, segment[1:]))
        er = abs(segment[-1]-segment[0]) / movement if movement else None
        if history and history[-1][1] and not bc:
            exits.append(i)
        if bc and er is not None and er < .3 and any(i-20 <= j <= i for j in exits):
            triggers.append(i)
        capped = any(i-9 <= j <= i and (not exits or j > exits[-1]) for j in triggers)
        history.append((i, bc, 0 if not bc else 50 if capped else 100))
    return history


class DailySignals(unittest.TestCase):
    def test_eligible_on_day_20_not_day_21_and_includes_trigger(self):
        cap = paper.ErCap()
        self.assertEqual(cap.target(0, True, .05), 100)  # start-on is not a re-entry
        self.assertEqual(cap.target(1, False, .2), 0)
        for i in range(2, 21):
            self.assertEqual(cap.target(i, True, .30), 100)  # strict ER threshold
        for i in range(21, 31):
            self.assertEqual(cap.target(i, True, .2), 50)
        self.assertEqual(cap.target(31, True, .2), 100)

    def test_refresh_and_reset(self):
        cap = paper.ErCap()
        sequence = [(True, .1), (False, .1), (True, .1)] + [(True, .8)]*8
        for i, (bc, er) in enumerate(sequence):
            cap.target(i, bc, er)
        self.assertEqual(cap.target(11, True, .1), 50)
        for i in range(12, 21):
            self.assertEqual(cap.target(i, True, .7), 50)
        self.assertEqual(cap.target(21, True, .7), 100)
        cap.target(22, False, .9)
        self.assertEqual(cap.target(23, True, .1), 50)
        self.assertEqual(cap.target(24, False, .1), 0)
        self.assertEqual(cap.target(25, True, None), 100)

    def test_drawdown_boundaries_and_latch(self):
        prices = [100.] * 252
        self.assertFalse(paper.bcer(rows(prices))["b"])
        for price, expected in [(80., True), (79.99, False), (90., False),
                                (90.01, True), (85., True)]:
            prices.append(price)
            self.assertEqual(paper.bcer(rows(prices))["c"], expected)

    def test_replay_against_event_history(self):
        data = sample(1080)
        expected = reference(data)
        self.assertEqual({t for _, _, t in expected}, {0, 50, 100})
        # Check actual transition days, their neighbors, and the final day.
        indices = {expected[0][0], expected[-1][0]}
        for before, after in zip(expected, expected[1:]):
            if before[2] != after[2]:
                indices.update([before[0], after[0]])
        for i, _, target in expected:
            if i in indices:
                actual = paper.bcer(data[:i+1])
                self.assertEqual((actual["date"], actual["target_pct"], actual["er_active"]),
                                 (data[i][0], target, target == 50))

    def test_unusable_input_never_invents_an_off_signal(self):
        self.assertFalse(paper.bcer(sample(251))["ok"])
        prices = sample(300)
        for bad in [[*prices, prices[-1]], prices[:-1] + [(prices[-1][0], math.nan)],
                    prices[:-1] + [(prices[-1][0], 0.)]]:
            self.assertNotIn("target_pct", paper.bcer(bad))

    def test_endpoint_and_snapshot_use_same_completed_close(self):
        data = sample(1805)
        from datetime import datetime, timezone
        times = [int(datetime.fromisoformat(d).replace(hour=16,tzinfo=timezone.utc).timestamp())
                 for d, _ in data]
        upstream = {"chart": {"result": [{"meta": {}, "timestamp": times,
                    "indicators": {"quote": [{"close": [p for _, p in data]}]}}]}}
        with ExitStack() as s:
            for f in ["prefetch", "markets", "headlines", "weather"]:
                s.enter_context(patch.object(paper, f, return_value=[]))
            s.enter_context(patch.object(paper, "get", return_value=upstream))
            s.enter_context(patch.object(paper, "session_over",
                                         side_effect=lambda _, d: d != data[-1][0]))
            original = {"ok": True, "date": data[-2][0], "signal": 1}
            gate = s.enter_context(patch.object(paper, "gate", return_value=original))
            api, err = paper.build_payload()
            self.assertIsNone(err)
            self.assertIs(api["gate"], original)
            gate.assert_called_once_with([d for d, _ in data[:-1]],
                                         [round(p,4) for _, p in data[:-1]])
            self.assertEqual(api["bcer"], paper.bcer(data[:-1]))
            self.assertEqual(api["gate"]["date"], api["bcer"]["date"])
            self.assertEqual(paper.build_payload(prev_date=data[-2][0])[0]["bcer"], api["bcer"])


if __name__ == "__main__":
    unittest.main()
