"""Standalone source publication recovery over a loopback controller."""

import asyncio
import unittest

from test_node_agent import BATCH, EnrolledLab, drive

from ratatoss.controller_client import ControllerUnavailable


class PublicationRecoveryTests(EnrolledLab):
    def restart_source(self, source):
        source.store.close()
        source.download_dir.rmdir()
        return self.agent("a")

    def discard_reply(self, source, calls, *, commit):
        request = source.client.request

        def drop_publication(method, path, **kwargs):
            if method == "POST" and path == "/v1/jobs":
                calls.append((kwargs["body"], kwargs["key"]))
                if commit:
                    request(method, path, **kwargs)
                raise ControllerUnavailable("synthetic connection loss")
            return request(method, path, **kwargs)

        source.client.request = drop_publication

    def test_restart_reuses_original_payload_and_key_for_both_ambiguous_outcomes(self):
        async def scenario():
            a, b, c = await self.enrolled("a", "b", "c")
            for target in (b, c):
                self.connect(a, target)
            targets = [c.credentials.device_id, b.credentials.device_id]

            for commit in (False, True):
                with self.subTest(controller_committed=commit):
                    calls = []
                    self.discard_reply(a, calls, commit=commit)
                    created = await a.create_job(self.source_file(BATCH), targets)
                    job_id = created["job_id"]
                    self.assertFalse(created["published"])
                    self.assertEqual(self.row("SELECT count(*) FROM jobs WHERE job_id = ?", (job_id,))[0],
                                     int(commit))

                    a = self.restart_source(a)
                    request = a.client.request

                    def record_publication(method, path, *, request=request, calls=calls, **kwargs):
                        if method == "POST" and path == "/v1/jobs":
                            calls.append((kwargs["body"], kwargs["key"]))
                        return request(method, path, **kwargs)

                    a.client.request = record_publication
                    view = next(job for job in (await a.snapshot())["jobs"] if job["job_id"] == job_id)
                    self.assertEqual(view["state"], "UNPUBLISHED")
                    await drive([a], lambda: job_id in a.reconciled, timeout=2)
                    self.assertEqual(len(calls), 2)
                    self.assertTrue(calls[0] == calls[1], "Publication payload or key changed after restart")
                    self.assertEqual(calls[0][1], job_id)
                    self.assertEqual(calls[0][0]["target_device_ids"], targets)
                    self.assertEqual(self.row("SELECT count(*) FROM offers WHERE job_id = ?", (job_id,))[0], 2)

        asyncio.run(scenario())

    def test_local_cancel_does_not_republish_after_restart(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            self.discard_reply(a, [], commit=False)
            created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            job_id = created["job_id"]
            a = self.restart_source(a)
            self.assertEqual((await a.cancel_job(job_id))["state"], "CANCELED")
            a = self.restart_source(a)
            self.discard_reply(a, calls := [], commit=True)
            await a.tick()
            self.assertEqual(calls, [])
            self.assertTrue(a.store.local_job(job_id)["closed"])
            self.assertIsNone(self.row("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)))

        asyncio.run(scenario())

    def test_cancel_after_lost_success_reply_closes_remote_job_without_republishing(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            self.discard_reply(a, [], commit=True)
            created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            job_id = created["job_id"]

            def offline(*args, **kwargs):
                raise ControllerUnavailable("synthetic connection loss")

            a.client.request = offline
            self.assertEqual((await a.cancel_job(job_id))["state"], "CANCELED")
            self.assertEqual(self.row("SELECT state FROM jobs WHERE job_id = ?", (job_id,))[0], "OPEN")
            a = self.restart_source(a)
            self.discard_reply(a, calls := [], commit=True)
            await a.tick()
            self.assertEqual(calls, [])
            self.assertEqual(self.row("SELECT state FROM jobs WHERE job_id = ?", (job_id,))[0], "CANCELED")

        asyncio.run(scenario())

    def test_malformed_intent_does_not_block_unrelated_publication(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            self.discard_reply(a, [], commit=False)
            targets = [b.credentials.device_id]
            invalid = (await a.create_job(self.source_file(BATCH), targets))["job_id"]
            valid = (await a.create_job(self.source_file(BATCH), targets))["job_id"]
            journal = a.store.root / "controller-publications" / f"{invalid}.json"
            journal.write_text("{", encoding="utf-8")

            a = self.restart_source(a)
            await drive([a], lambda: valid in a.reconciled, timeout=2)
            view = next(job for job in (await a.snapshot())["jobs"] if job["job_id"] == invalid)
            self.assertEqual(view["state"], "UNPUBLISHED")
            self.assertEqual(view["error"], "PUBLICATION_NOT_AVAILABLE")
            self.assertIsNone(self.row("SELECT 1 FROM jobs WHERE job_id = ?", (invalid,)))
            self.assertEqual((await a.cancel_job(invalid))["state"], "CANCELED")

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
