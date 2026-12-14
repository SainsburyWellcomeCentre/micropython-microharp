import time as _t
import unittest
from unittest.mock import patch

from microharp.clock import Clock
from microharp.clock import _ticks_us as _tus


class ClockTests(unittest.TestCase):
    def test_set_seconds(self):
        clock = Clock()
        with patch("microharp.clock._ticks_us", return_value=100000):
            clock.set_seconds(1000)
            self.assertEqual(clock.now(), (1000, 0))
            clock.set_seconds(2000, anchor_us=150000)
            self.assertEqual(clock.now(), (2000, 0))

    def test_latency_compensation(self):
        clock = Clock()
        with patch("microharp.clock._ticks_us", return_value=100000):
            clock.set_seconds(0)
            self.assertEqual(clock.now(), (0, 0))
            clock.set_seconds(0, latency_us=100)
            self.assertEqual(clock.now(), (0, 3))

    def test_maintain_anchor(self):
        c = Clock()
        c._store(100, _t.ticks_add(_tus(), -3_500_000))
        seq0 = c._seq[0]
        self.assertEqual(c.now()[0], 103, "now() counts whole seconds past a stale anchor")
        self.assertTrue(c._seconds == 100 and c._seq[0] == seq0, "now() leaves the anchor untouched")
        c.maintain()
        self.assertTrue(
            c._seconds == 103 and c._seq[0] == seq0 + 2, "maintain() re-anchors under the seqlock"
        )
        self.assertEqual(c.now()[0], 103, "now() unchanged by maintain()")

    def test_concurrent_reanchor(self):
        # CPython threads can't switch inside the reader's two-field window, so
        # simulate the other core instead: reading `_seconds` triggers a complete
        # writer re-anchor to an equivalent pair (s-1, e-1 s) before `_epoch_us`
        # is read.  Without the seqlock the reader would pair s with e-1 s and
        # jump forward by one second.
        class _RacyClock(Clock):
            __slots__ = ("_racing",)

            @property
            def _seconds(self):  # type: ignore[override]
                v = Clock._seconds.__get__(self)  # type: ignore[attr-defined]
                if self._racing:
                    self._racing -= 1
                    e = Clock._epoch_us.__get__(self)  # type: ignore[attr-defined]
                    self._store(v - 1, _t.ticks_add(e, -1_000_000))
                return v

            @_seconds.setter
            def _seconds(self, v):
                Clock._seconds.__set__(self, v)  # type: ignore[attr-defined]

        rc = _RacyClock()
        rc._racing = 0
        rc.set_seconds(1000)
        s_ref, t_ref = rc.now()
        rc._racing = 1
        s_got, t_got = rc.now()
        jump = (s_got * 31250 + t_got) - (s_ref * 31250 + t_ref)
        self.assertTrue(
            rc._racing == 0 and 0 <= jump < 31250 // 2,
            f"seqlock: mid-read re-anchor retried, no 1 s jump ({jump})",
        )
