import asyncio
from unittest.mock import patch

from ratatoss.controller_client import ControllerError, ControllerUnavailable

from test_neon_outbox import OutboxFixture


class OutboxRetryTests(OutboxFixture):
    async def test_waiting_flusher_checks_the_backoff_set_by_in_flight_request(self):
        job = self.queue_job()
        in_flight, release, contender_started = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(method, path, *, body, key):
            in_flight.set()
            await release.wait()
            raise ControllerError(429, "RATE_LIMITED", retry_after=90)

        async def contender():
            contender_started.set()
            return await self.agent._flush_job(job)

        with patch.object(self.agent, "_call", side_effect=send) as transport:
            first = asyncio.create_task(self.agent._flush_job(job))
            second = None
            try:
                await asyncio.wait_for(in_flight.wait(), 2)
                second = asyncio.create_task(contender())
                await asyncio.wait_for(contender_started.wait(), 2)
            finally:
                release.set()
                tasks = [first] if second is None else [first, second]
                await asyncio.wait_for(asyncio.gather(*tasks), 2)

        self.assertEqual(transport.await_count, 1)
        self.assertEqual(len(self.store.pending_events(job)), 1)

    async def test_retry_after_holds_head_for_all_callers_and_replays_same_request(self):
        for retry_after in (90, 0):
            with self.subTest(retry_after=retry_after):
                job = self.queue_job()
                rate_limit = ControllerError(429, "RATE_LIMITED", retry_after=retry_after)
                with patch.object(self.agent, "_call", side_effect=[rate_limit, {}]) as send:
                    self.assertTrue(await self.agent._flush_job(job))
                    first_request = send.await_args
                    self.assertEqual(self.agent._backoff[job], self.now + retry_after)
                    if retry_after:
                        self.now += retry_after - 1
                        self.assertTrue(await self.agent._flush_job(job))
                        self.assertEqual(send.await_count, 1)
                        self.now += 1
                    self.assertTrue(await self.agent._flush_job(job))
                    self.assertEqual(send.await_count, 2)
                    self.assertEqual(send.await_args, first_request)
                self.assertEqual(self.store.pending_events(job), ())

    async def test_failures_without_retry_after_use_bounded_jitter(self):
        for error, online in ((ControllerError(503, "UNAVAILABLE"), True),
                              (ControllerUnavailable(), False)):
            with self.subTest(error=type(error).__name__):
                delays = []
                for _ in range(6):
                    job = self.queue_job()
                    with patch.object(self.agent, "_call", side_effect=error) as send:
                        self.assertIs(await self.agent._flush_job(job), online)
                        delay = self.agent._backoff.get(job, 0) - self.now
                        self.assertGreaterEqual(delay, 1)
                        self.assertLessEqual(delay, 30)
                        delays.append(delay)
                        await self.agent._flush_job(job)
                        self.assertEqual(send.await_count, 1)
                    self.assertEqual(len(self.store.pending_events(job)), 1)
                self.assertGreater(len(set(delays)), 1)
