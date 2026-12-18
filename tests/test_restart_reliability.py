"""P05 R3.2: source publication and receiver recovery across node and controller restarts."""

import asyncio
import unittest
from unittest.mock import patch
from uuid import uuid4

from test_node_agent import BATCH, LINK, EnrolledLab, drive


class RestartReliabilityTests(EnrolledLab):
    def restart(self, agent, name):
        agent.store.close()
        agent.download_dir.rmdir()
        return self.agent(name)

    def test_publication_record_without_local_job_is_dropped_and_never_published(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            orphan = str(uuid4())
            await a.prepare_publication(orphan, [b.credentials.device_id])
            record = a.store.root / "controller-publications" / f"{orphan}.json"
            self.assertTrue(record.exists())
            a = self.restart(a, "a")
            self.assertFalse(record.exists())
            self.assertNotIn(orphan, a.unpublished)
            await drive([a], lambda: a.online, timeout=2)
            self.assertIsNone(self.row("SELECT 1 FROM jobs WHERE job_id = ?", (orphan,)))

        asyncio.run(scenario())

    def test_crash_after_announce_before_record_removal_does_not_duplicate_offers(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            # Keep the journal at the boundary immediately after local announce.
            with patch.object(a, "discard_publication") as discard:
                created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            job_id = created["job_id"]
            self.assertTrue(created["published"])
            discard.assert_called_once_with(job_id)
            record = a.store.root / "controller-publications" / f"{job_id}.json"
            self.assertTrue(record.exists())
            offer_id, = self.row("SELECT offer_id FROM offers WHERE job_id = ?", (job_id,))
            a = self.restart(a, "a")
            self.assertIn(job_id, a.unpublished)
            await drive([a], lambda: job_id not in a.unpublished and job_id in a.reconciled, timeout=3)
            self.assertFalse(record.exists())
            offers = self.db.execute("SELECT offer_id FROM offers WHERE job_id = ?", (job_id,))
            self.assertEqual([row[0] for row in offers], [offer_id])

        asyncio.run(scenario())

    def test_receiver_and_controller_restart_midway_still_complete_with_one_copy(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            target = b.credentials.device_id
            self.routes[a.credentials.device_id, target] = LINK
            source = self.source_file(3 * BATCH)
            payload = source.read_bytes()
            created = await a.create_job(source, [target])
            job_id = created["job_id"]
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)

            def acknowledged():
                return self.row("SELECT batch_id FROM inventory WHERE job_id = ? AND device_id = ?",
                                (job_id, target))

            await drive([a, b], acknowledged)
            await b.stop()
            saved = b.store.inventory(job_id)
            self.assertIn(acknowledged()[0], saved)
            self.assertLess(len(saved), 3)
            self.assertEqual(b.store.local_job(job_id)["verified_bytes"], len(saved) * BATCH)
            b = self.restart(b, "b")
            self.assertEqual(b.store.inventory(job_id), saved)
            self.runtime.startup()
            a._next_heartbeat = 0
            await drive([a, b], lambda: self.row("SELECT state FROM jobs WHERE job_id = ?",
                                                 (job_id,))[0] == "COMPLETE", timeout=30)
            for batch_id in saved:
                self.assertEqual(self.row(
                    "SELECT count(*) FROM assignments WHERE job_id = ? AND target_device_id = ? AND batch_id = ?",
                    (job_id, target, batch_id),
                )[0], 1, f"Verified batch {batch_id} received another assignment after restart")
            received = [p for p in b.download_dir.iterdir()]
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0].read_bytes(), payload)

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
