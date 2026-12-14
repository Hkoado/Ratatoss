"""Observed transfer rate and ETA per recipient (ticket U04).

``verified_bytes`` grows in whole-batch steps. Estimate speed from a baseline
and subsequent changes, using at least two intervals when available. Polls
without progress age the estimate but leave the measured speed unchanged.
"""

from __future__ import annotations

from collections import deque

WINDOW_S = 10.0
STALL_FACTOR = 3.0  # uncalibrated multiplier for recent verification cadence


def _unknown() -> dict:
    return {"speed_bps": None, "eta_seconds": None}


class RateTracker:
    def __init__(self, window_s: float = WINDOW_S):
        self.window_s = window_s
        self._points: dict[tuple, deque[tuple[float, int]]] = {}

    def forget(self, key: tuple) -> None:
        self._points.pop(key, None)

    def observe(self, key: tuple, verified: int, total: int, now: float, *,
                live: bool = True, complete: bool | None = None) -> dict:
        """Return speed_bps and eta_seconds; ``None`` means unknown.

        ``live`` is False while offline, closed or otherwise unable to move:
        history is dropped so a reconnect never averages across the gap.
        Pass ``complete`` when publication or a receipt determines completion.
        Otherwise full verification of a nonempty file determines completion.
        """
        all_bytes = total > 0 and verified >= total
        if complete or (complete is None and all_bytes):
            self.forget(key)
            return {"speed_bps": None, "eta_seconds": 0.0}
        if not live or all_bytes:
            self.forget(key)
            return _unknown()
        points = self._points.get(key)
        if points is None:
            points = self._points[key] = deque()
        if points and (verified < points[-1][1] or now < points[-1][0]):
            points.clear()  # counter decreased or clock restarted
        if not points:
            points.append((now, verified))
            return _unknown()
        if verified > points[-1][1]:
            if now == points[-1][0]:
                points[-1] = (now, verified)
            else:
                points.append((now, verified))
            # Anchor the window to the latest progress, retaining two intervals
            # even when batch verification is too sparse for the time window.
            cutoff = now - self.window_s
            while len(points) > 3 and points[0][0] < cutoff:
                points.popleft()
        if len(points) < 2:
            return _unknown()
        t_anchor, b_anchor = points[0]
        t_last, b_last = points[-1]
        span = t_last - t_anchor
        elapsed = now - t_last
        # A recent short gap between batch completions can be caused by overlap.
        interval = max(t_last - points[-2][0], span / (len(points) - 1))
        if elapsed > max(self.window_s, STALL_FACTOR * interval):
            return _unknown()
        speed = (b_last - b_anchor) / span
        eta = (total - verified) / speed - elapsed
        if eta <= 0:
            return _unknown()  # the prediction expired while bytes are still missing
        return {"speed_bps": speed, "eta_seconds": eta}
