"""Exercise delivery recovery through the loopback API with synthetic transport."""

import asyncio
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import test_node_agent
import test_paired_transfer
import test_pairing
from ratatoss.agent import NodeAgent
from ratatoss.store import NodeStore
from test_node_agent import BATCH, BUDGET, LINK, PIECE, Browser, NodeServer, wait


class DeliveryRetryFlow:
    def launch(self, make_agent):
        server = NodeServer(make_agent)
        self.addCleanup(server.agent.store.close)
        self.addCleanup(server.close)
        return server, Browser(server.port).open()

    def retry_after_conflict(self, source, target, relaunch, fixture, croc, receiver, receipt_count, release):
        source_node, sender = source
        target_node, recipient = target
        target_id = recipient.state()["device"]["device_id"]
        job_id = sender.post("/api/jobs", {"path": str(fixture), "target_device_ids": [target_id]})["job_id"]
        offer = wait(lambda: next((item for item in recipient.state()["offers"]
                                   if item["state"] == "PENDING"), None))
        recipient.post(f"/api/offers/{offer['offer_id']}/decision", {"decision": "ACCEPT", "allow_forward": False})
        store = target_node.agent.store
        initial = store.local_job(job_id)
        self.assertEqual(initial["delivery_state"], "PLANNED")
        original = Path(initial["delivery_path"])
        original.write_bytes(b"Existing user file")
        occupied = original.with_name("occupied.bin")
        occupied.write_bytes(b"Second user file")
        release()
        wait(lambda: store.local_job(job_id)["delivery_state"] == "PATH_CONFLICT")
        inventory = store.local_job(job_id)["inventory"]
        self.assertEqual(inventory, tuple(range(len(initial["manifest"].batches))))
        received = croc.spawns[receiver, "RX"]
        self.assertGreater(received, 0)
        self.assertEqual(receipt_count(source_node, job_id), 0)

        target_node.close()
        self.assertFalse(target_node.thread.is_alive())
        store.close()
        restarted, recipient = relaunch()
        store = restarted.agent.store

        def target_view():
            return next((job for job in recipient.state()["jobs"] if job["job_id"] == job_id), {})

        view = wait(target_view)
        route = f"/api/jobs/{job_id}/retry-delivery"
        status, _, _ = recipient.request("POST", route, {"file_name": "new.bin"}, csrf=False)
        self.assertEqual(status, 403)
        sender.post(route, {"file_name": "new.bin"}, want=409)
        for unsafe in ("../escape.bin", r"sub\name.bin", r"C:\other.bin", "NUL.bin", "COM¹.bin", "trailing.", "\ud800.bin"):
            with self.subTest(unsafe=unsafe):
                result = recipient.post(route, {"file_name": unsafe}, want=400)
                self.assertEqual(result["error"]["code"], "INVALID_FILE_NAME")

        self.assertEqual(view["error"], "PATH_CONFLICT")
        self.assertTrue(view["can_retry_delivery"])
        self.assertFalse(view["progress"]["file_verified"])
        self.assertIsNone(view["progress"]["location"])
        self.assertEqual(recipient.post(route, {"file_name": ""}, want=400)["error"]["code"], "INVALID_FILE_NAME")
        result = recipient.post(route, {"file_name": occupied.name}, want=409)
        self.assertEqual(result["error"]["code"], "PATH_CONFLICT")
        ready = threading.Barrier(2, timeout=5)

        def deliver(file_name):
            ready.wait()
            status, result, _ = recipient.request("POST", route, {"file_name": file_name})
            return status, file_name, result

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, rejected = sorted(pool.map(deliver, ("Bản nhận mới.bin", "Một tên khác.bin")))
        self.assertEqual([winner[0], rejected[0]], [200, 409])
        alternative = original.with_name(winner[1])
        self.assertFalse(original.with_name(rejected[1]).exists())
        self.assertEqual(winner[2]["location"], str(alternative))
        self.assertEqual(hashlib.sha256(alternative.read_bytes()).digest(), hashlib.sha256(fixture.read_bytes()).digest())
        self.assertEqual(original.read_bytes(), b"Existing user file")
        self.assertEqual(occupied.read_bytes(), b"Second user file")
        self.assertEqual(store.local_job(job_id)["inventory"], inventory)
        self.assertEqual(croc.spawns[receiver, "RX"], received)

        def receipt_sent():
            job = target_view()
            return job if job.get("progress", {}).get("receipt") == "sent" else None

        final = wait(receipt_sent)
        self.assertIsNone(final["error"])
        self.assertFalse(final.get("can_retry_delivery", False))
        self.assertTrue(final["progress"]["file_verified"])
        self.assertEqual(final["progress"]["location"], str(alternative))
        self.assertEqual(receipt_count(source_node, job_id), 1)

        restarted.close()
        self.assertFalse(restarted.thread.is_alive())
        store.close()
        final_node, recipient = relaunch()
        recipient.post(route, {"file_name": "again.bin"}, want=409)
        self.assertFalse(original.with_name("again.bin").exists())
        self.assertEqual(final_node.agent.store.local_job(job_id)["delivery_path"], str(alternative))
        self.assertEqual(final_node.agent.store.local_job(job_id)["inventory"], inventory)
        self.assertEqual(receipt_count(source_node, job_id), 1)


class StandaloneDeliveryRetryTests(DeliveryRetryFlow, test_node_agent.Lab):
    pair = test_node_agent.EndToEndTests.pair

    def test_retry_delivery_from_preserved_inventory(self):
        downloads = self.root / "receiver"
        downloads.mkdir()

        def receiver():
            return NodeAgent(NodeStore(self.root / "b"), self.client(), adapters=lambda _link: self.croc.node("b"),
                             budgets={LINK: BUDGET}, download_dir=downloads, max_source_bytes=1 << 20,
                             heartbeat_s=0.2, poll_s=0.05, status_s=0.2, piece_size=PIECE, batch_size=BATCH)

        source = self.launch(lambda: self.agent("a"))
        target = self.launch(receiver)
        ids = [tab.post("/api/enroll", {"enrollment_code": self.enrollment_code(), "display_name": name})["device_id"]
               for (_, tab), name in zip((source, target), "AB")]
        self.pair(source, target)
        wait(lambda: any(item["state"] == "ACTIVE" for item in source[1].state()["pairs"]))

        def enable_route():
            self.routes[tuple(ids)] = LINK

        def receipt_count(_source, job_id):
            return self.row("SELECT count(*) FROM receipts WHERE job_id = ?", (job_id,))[0]

        self.retry_after_conflict(source, target, lambda: self.launch(receiver), self.source_file(BATCH + 5),
                                  self.croc, "b", receipt_count, enable_route)


class PairedDeliveryRetryTests(DeliveryRetryFlow, test_pairing.Fixture):
    paired_adapters = test_paired_transfer.PairedTransferTests.paired_adapters
    paired_node = test_paired_transfer.PairedTransferTests.paired_node

    def test_retry_delivery_from_preserved_inventory(self):
        croc = self.paired_adapters()
        released = threading.Event()
        transport = croc.node("A")

        class HeldSender:
            async def send(self, *args, **kwargs):
                while not released.is_set():
                    await asyncio.sleep(0.01)
                return await transport.send(*args, **kwargs)

        def make_source():
            node = self.paired_node(self.a, "A", croc)
            node.source.adapters = lambda _profile: HeldSender()
            return node

        def launch_target():
            return self.launch(lambda: self.paired_node(self.b, "B", croc))

        def receipt_count(source, job_id):
            with closing(source.agent.runtime.connect()) as db:
                return db.execute("SELECT count(*) FROM receipts WHERE job_id = ?", (job_id,)).fetchone()[0]

        fixture = self.root / "delivery.bin"
        fixture.write_bytes(b"Paired delivery" * 96)
        self.retry_after_conflict(self.launch(make_source), launch_target(), launch_target, fixture,
                                  croc, "B", receipt_count, released.set)
