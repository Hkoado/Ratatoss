"""Scheduler survives tick failures; PLARS decision log stays bounded."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ratatoss.controller.control_api import create_control_app
from ratatoss.controller.runtime import ControllerRuntime
from test_embedded_roster_lock import EmbeddedRosterLockTests as _Base


class RosterCleanupTests(_Base):
    def test_unlink_permission_error_does_not_block_tick(self):
        with self.runtime.transaction() as registry:
            registry.db.execute("UPDATE jobs SET state = 'CANCELED', closed_at_ms = created_at_ms")
        calls = []
        real_tick = ControllerRuntime.tick

        def counted(runtime):
            calls.append(1)
            return real_tick(runtime)

        def locked(self, *args, **kwargs):
            raise PermissionError("antivirus holds the roster")

        with patch.object(Path, "unlink", locked), patch.object(ControllerRuntime, "tick", counted):
            self.runtime.tick()
            self.runtime.tick()
        self.assertEqual(len(calls), 2)


class SchedulerLoopTests(unittest.TestCase):
    def test_unexpected_tick_error_does_not_kill_scheduler(self):
        ticks = []

        class Runtime:
            def startup(self):
                pass

            def tick(self):
                ticks.append(1)
                if len(ticks) == 1:
                    raise RuntimeError("boom")

        app = create_control_app(Runtime(), identify=lambda *a: None, active_pair_id=lambda *a: None,
                                 tick_seconds=0.01)

        async def exercise():
            async with app.router.lifespan_context(app):
                async with asyncio.timeout(5):
                    while len(ticks) < 3:
                        await asyncio.sleep(0.01)

        asyncio.run(exercise())
        self.assertGreaterEqual(len(ticks), 3)


class DecisionLogRotationTests(unittest.TestCase):
    def test_rotation_bounds_total_size_and_keeps_json_lines(self):
        from ratatoss.plars_decision_log import append_lines
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plars.jsonl"
            line = json.dumps({"n": "x" * 100}) + "\n"
            for _ in range(200):
                append_lines(path, [line], max_bytes=1000, backups=3)
            files = sorted(Path(tmp).iterdir())
            self.assertLessEqual(len(files), 4)
            self.assertLessEqual(sum(f.stat().st_size for f in files), 4 * 1000)
            for file in files:
                for text in file.read_text(encoding="utf-8").splitlines():
                    json.loads(text)
            self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
