# U04 rates evidence

Scope: `ratatoss/progress_rates.py` (new), `tests/test_progress_rates.py` (new), `ratatoss/agent.py` (`_target_view`, `_job_view`, one `_rates` field plus import).

Method: `progress.speed_bps` (bytes/s) and `progress.eta_seconds` come only from the `verified_bytes` delta over `NodeAgent.clock` (monotonic), 10 s sliding window, keyed per (job, target). Unknown is `null`. Offline, closed, decrease, stall and clock restart drop history. Completion gives speed `null`, ETA 0. `job.scheduler = status.get("scheduler")`, `null` if absent. No controller data is mutated, and a target view only uses that target's own bytes.

Run (controlled clock, real `_job_view` / `_target_view` on a real `NodeAgent`):
- RED: 4 of 9 errors/failures before implementation (no `speed_bps`/`scheduler` fields).
- GREEN: `test_progress_rates.py` Ran 9 tests, OK.
- Regression: `test_node_agent.py` Ran 23 tests, OK (74 s).

Not run: real Chrome/Playwright (no UI edits), real Croc transfers, measured throughput. No numbers were measured; values in tests are synthetic clock inputs.
