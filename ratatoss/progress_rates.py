"""Observed transfer rate and ETA per recipient (ticket U04).

Rates come only from the delta of ``verified_bytes`` over the caller's
monotonic clock. Nothing is estimated before two observations exist, and the
tracker never touches controller data.
"""

from __future__ import annotations

from collections import deque

WINDOW_S = 10.0


def _unknown() -> dict:
    return {"speed_bps": None, "eta_seconds": None}


class RateTracker:
    def __init__(self, window_s: float = WINDOW_S):
        self.window_s = window_s
        self._samples: dict[tuple, deque] = {}

    def forget(self, key: tuple) -> None:
        self._samples.pop(key, None)

    def observe(self, key: tuple, verified: int, total: int, now: float, *,
                live: bool = True, complete: bool = False) -> dict:
        """Return speed_bps and eta_seconds; ``None`` means unknown.

        ``live`` is False while offline, closed or otherwise unable to move:
        history is dropped so a reconnect never averages across the gap.
        """
        if complete or (total > 0 and verified >= total):
            self._samples.pop(key, None)
            return {"speed_bps": None, "eta_seconds": 0.0}
        if not live:
            self._samples.pop(key, None)
            return _unknown()
        samples = self._samples.setdefault(key, deque())
        if samples and (verified < samples[-1][1] or now < samples[-1][0]):
            samples.clear()  # counter decreased or clock restarted
        if samples and samples[-1][0] == now:
            samples[-1] = (now, verified)
        else:
            samples.append((now, verified))
        # Keep one anchor at or before the window start; drop older samples.
        while len(samples) > 2 and now - samples[1][0] >= self.window_s:
            samples.popleft()
        oldest_t, oldest_b = samples[0]
        elapsed = now - oldest_t
        delta = verified - oldest_b
        if len(samples) < 2 or elapsed <= 0 or delta <= 0:
            return _unknown()
        speed = delta / elapsed
        return {"speed_bps": speed, "eta_seconds": max(total - verified, 0) / speed}
