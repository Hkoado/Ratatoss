import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ratatoss.agent import NodeAgent
from ratatoss.store import NodeStore


class OutboxFixture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(NodeStore(root / "store"))
        self.source = root / "fixture.bin"
        self.source.write_bytes(b"synthetic outbox fixture")
        self.now = 100.0
        self.agent = NodeAgent(
            self.store, None, adapters=lambda _: None, budgets={}, max_source_bytes=1024,
            load_saved_credentials=False, clock=lambda: self.now,
        )

    def queue_job(self):
        job_id = str(uuid4())
        self.store.import_source(job_id, str(uuid4()), self.source, max_bytes=1024)
        self.store.announce(job_id)
        return job_id


class OutboxConcurrencyTests(OutboxFixture):
    async def test_same_job_serialized_while_another_job_can_send(self):
        first, second = self.queue_job(), self.queue_job()
        in_flight, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(method, path, *, body, key):
            calls.append((path, key))
            if f"/jobs/{first}/" in path:
                in_flight.set()
                await release.wait()

        with patch.object(self.agent, "_call", side_effect=send):
            flusher = asyncio.create_task(self.agent._flush_job(first))
            duplicate = None
            try:
                await asyncio.wait_for(in_flight.wait(), 2)
                duplicate = asyncio.create_task(self.agent._flush_job(first))
                await asyncio.wait_for(self.agent._flush_job(second), 2)
            finally:
                release.set()
                tasks = [flusher] if duplicate is None else [flusher, duplicate]
                await asyncio.wait_for(asyncio.gather(*tasks), 2)

        self.assertEqual(len(calls), 2)
        self.assertEqual(self.store.pending_events(first), ())
        self.assertEqual(self.store.pending_events(second), ())

    async def test_follow_up_snapshot_waits_for_in_flight_request(self):
        job = self.queue_job()
        original = self.store.pending_events(job)[0]["request_key"]
        in_flight, release, contender_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = []

        async def send(method, path, *, body, key):
            calls.append(key)
            if key == original:
                in_flight.set()
                await release.wait()

        async def contender():
            contender_started.set()
            return await self.agent._flush_job(job)

        with patch.object(self.agent, "_call", side_effect=send):
            first = asyncio.create_task(self.agent._flush_job(job))
            second = None
            try:
                await asyncio.wait_for(in_flight.wait(), 3)
                await asyncio.to_thread(self.store.announce, job)
                events = await asyncio.to_thread(self.store.pending_events, job)
                self.assertEqual(events[0]["request_key"], original)
                follow_up = events[1]["request_key"]
                second = asyncio.create_task(contender())
                await asyncio.wait_for(contender_started.wait(), 3)
            finally:
                release.set()
                tasks = [first] if second is None else [first, second]
                await asyncio.wait_for(asyncio.gather(*tasks), 3)

        self.assertEqual(calls, [original, follow_up])
        self.assertEqual(self.store.pending_events(job), ())
