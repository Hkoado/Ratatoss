"""Observed transfer rate and ETA per recipient (ticket U04).

``verified_bytes`` grows in whole-batch steps, so the rate is computed from
change points (the instants the counter moved), never from poll samples.
Nothing is estimated before two points exist, and the tracker never touches
controller data.
"""

from __future__ import annotations

WINDOW_S = 10.0
STALL_FACTOR = 3.0      # proposal: stalled after 3 x the last step interval ...
STALL_MIN_S = 30.0      # ... but never sooner than this (proposal, not measured)


def _unknown() -> dict:
    return {"speed_bps": None, "eta_seconds": None}


class RateTracker:
    def __init__(self, window_s: float = WINDOW_S):
        self.window_s = window_s
        # key -> [(t, bytes), ...]; points[0] is the first observation until a
        # second real change point exists (self._baseline marks that).
        self._points: dict[tuple, list] = {}
        self._baseline: set[tuple] = set()

    def forget(self, key: tuple) -> None:
        self._points.pop(key, None)
        self._baseline.discard(key)

    def observe(self, key: tuple, verified: int, total: int, now: float, *,
                live: bool = True, complete: bool = False) -> dict:
        """Return speed_bps and eta_seconds; ``None`` means unknown.

        ``live`` is False while offline, closed or otherwise unable to move:
        history is dropped so a reconnect never averages across the gap.
        """
        if complete or (total > 0 and verified >= total):
            self.forget(key)
            return {"speed_bps": None, "eta_seconds": 0.0}
        if not live:
            self.forget(key)
            return _unknown()
        points = self._points.setdefault(key, [])
        if points and (verified < points[-1][1] or now < points[-1][0]):
            points.clear()  # counter decreased or clock restarted
        if not points:
            points.append((now, verified))
            self._baseline.add(key)
            return _unknown()
        if verified > points[-1][1]:
            if now == points[-1][0]:
                points[-1] = (now, verified)
            else:
                points.append((now, verified))
            if len(points) >= 3 and key in self._baseline:
                points.pop(0)  # the first observation is not a real change point
                self._baseline.discard(key)
            self._trim(points, now)
        if len(points) < 2:
            return _unknown()
        (t_anchor, b_anchor), (t_last, b_last) = self._anchor(points, now), points[-1]
        interval = t_last - points[-2][0]
        if now - t_last > max(STALL_FACTOR * interval, STALL_MIN_S):
            return _unknown()  # stalled far longer than a step: no stale number
        speed = (b_last - b_anchor) / (t_last - t_anchor)
        eta = max(max(total - verified, 0) / speed - (now - t_last), 0.0)
        return {"speed_bps": speed, "eta_seconds": eta}

    def _anchor(self, points, now):
        in_window = [p for p in points if p[0] >= now - self.window_s]
        return in_window[0] if len(in_window) >= 2 else points[-2]

    def _trim(self, points, now) -> None:
        anchor = self._anchor(points, now) if len(points) >= 2 else points[0]
        del points[:points.index(anchor)]
