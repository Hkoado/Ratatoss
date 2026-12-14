"""Check receiving capacity through the loopback Node API with synthetic storage conditions."""

import errno
import shutil
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import test_node_agent as nodes
import test_paired_transfer as paired
import test_pairing
from ratatoss import store as store_module


class CapacityFlow:
    def launch(self, make_agent):
        server = nodes.NodeServer(make_agent)
        self.addCleanup(server.agent.store.close)
        self.addCleanup(server.close)
        return server, nodes.Browser(server.port).open()

    def check_blocked_offer(self, browser, store, job_id, offer_id):
        result = browser.post(f"/api/offers/{offer_id}/decision",
                              {"decision": "ACCEPT", "allow_forward": False}, want=507)
        self.assertEqual(result["error"]["code"], "NO_SPACE")
        self.assertIsNone(store.local_job(job_id))
        self.assertFalse((store.jobs / job_id).exists())

    @staticmethod
    def offer(browser, offer_id=None):
        return next((offer for offer in browser.state()["offers"]
                     if offer["state"] == "PENDING" and (offer_id is None or offer["offer_id"] == offer_id)), None)


class SharedVolumeCapacityTests(CapacityFlow, nodes.Lab):
    pair = nodes.EndToEndTests.pair

    def start_job(self):
        downloads = self.root / "new-downloads"
        source = self.launch(lambda: self.agent("a"))
        target = self.launch(lambda: self.agent("b", download_dir=downloads))
        (_, a), (b_server, b) = source, target
        ids = [browser.post("/api/enroll", {"enrollment_code": self.enrollment_code(),
                                           "display_name": name})["device_id"]
               for browser, name in ((a, "A"), (b, "B"))]
        self.pair(source, target)
        nodes.wait(lambda: any(item["state"] == "ACTIVE" for item in a.state()["pairs"]))
        fixture = self.source_file(nodes.BATCH + 5)
        job_id = a.post("/api/jobs", {"path": str(fixture), "target_device_ids": [ids[1]]})["job_id"]
        offer_id = nodes.wait(lambda: self.offer(b))["offer_id"]
        return b, b_server.agent.store, downloads, fixture, ids, job_id, offer_id

    def test_shared_volume_rechecks_before_consent(self):
        b, store, downloads, fixture, _, job_id, offer_id = self.start_job()
        size = fixture.stat().st_size
        usage = shutil.disk_usage(self.root)
        free = 2 * size

        def disk_usage(_path):
            if free is None:
                raise OSError(errno.EIO, "simulated capacity query failure")
            return usage._replace(free=free)

        with patch.object(shutil, "disk_usage", disk_usage):
            ready = self.offer(b, offer_id)
            self.assertEqual(ready.get("space"), {"location": str(downloads), "sufficient": True,
                                                 "volumes": [{"required_bytes": 2 * size, "free_bytes": free}]})
            # Space changes after the displayed snapshot. The actual ACCEPT must recheck.
            free -= 1
            self.check_blocked_offer(b, store, job_id, offer_id)
            self.assertFalse(downloads.exists())
            self.assertEqual(self.row("SELECT state FROM offers WHERE offer_id = ?", (offer_id,))[0], "PENDING")
            self.assertEqual(self.row("SELECT count(*) FROM assignments WHERE job_id = ?", (job_id,))[0], 0)
            self.assertFalse(self.offer(b, offer_id)["space"]["sufficient"])
            free = None
            self.assertIsNone(self.offer(b, offer_id)["space"])
            self.check_blocked_offer(b, store, job_id, offer_id)
            self.assertFalse(downloads.exists())
            free = 2 * size
            b.post(f"/api/offers/{offer_id}/decision", {"decision": "ACCEPT", "allow_forward": False})

    def test_manual_assembly_retry_uses_held_inventory(self):
        b, store, downloads, fixture, ids, job_id, offer_id = self.start_job()
        b.post(f"/api/offers/{offer_id}/decision", {"decision": "ACCEPT", "allow_forward": False})
        assemble = store_module.assemble_batches
        attempts = []
        blocked = True

        def assemble_or_fail(*args, **kwargs):
            attempts.append(time.monotonic())
            if blocked:
                raise OSError(errno.ENOSPC, "simulated destination exhausted")
            return assemble(*args, **kwargs)

        def view(error):
            return next((job for job in b.state()["jobs"] if job["job_id"] == job_id and job["error"] == error), None)

        with patch.object(store_module, "assemble_batches", assemble_or_fail):
            self.routes[tuple(ids)] = nodes.LINK
            failure = nodes.wait(lambda: view("NO_SPACE"))
            self.assertTrue(failure["can_retry_delivery"])
            self.assertFalse(failure["progress"]["file_verified"])
            self.assertIsNone(failure["progress"]["location"])
            self.assertEqual(list(downloads.iterdir()), [])
            inventory = store.local_job(job_id)["inventory"]
            self.assertEqual(inventory, (0, 1))
            receive_count = self.croc.spawns["b", "RX"]
            self.assertEqual(self.row("SELECT count(*) FROM receipts WHERE job_id = ?", (job_id,))[0], 0)
            time.sleep(1)
            self.assertEqual(len(attempts), 1, "periodic status ticks must not loop on ENOSPC")
            route = f"/api/jobs/{job_id}/retry-delivery"
            self.assertEqual(b.post(route, {"file_name": ""}, want=507)["error"]["code"], "NO_SPACE")
            blocked = False
            response = b.post(route, {"file_name": ""})
            self.assertEqual(response["location"], str(downloads / fixture.name))

        complete = nodes.wait(lambda: view(None))
        self.assertFalse(complete["can_retry_delivery"])
        self.assertTrue(complete["progress"]["file_verified"])
        self.assertEqual((downloads / fixture.name).read_bytes(), fixture.read_bytes())
        self.assertEqual(store.local_job(job_id)["inventory"], inventory)
        self.assertEqual(self.croc.spawns["b", "RX"], receive_count)
        nodes.wait(lambda: self.row("SELECT count(*) FROM receipts WHERE job_id = ? AND target_device_id = ?",
                                    (job_id, ids[1]))[0] == 1)


class SplitVolumeCapacityTests(CapacityFlow, test_pairing.Fixture):
    paired_adapters = paired.PairedTransferTests.paired_adapters
    paired_node = paired.PairedTransferTests.paired_node

    def test_paired_preflight_checks_each_volume_before_consent(self):
        croc = self.paired_adapters()
        source, sender = self.launch(lambda: self.paired_node(self.a, "A", croc))
        target, recipient = self.launch(lambda: self.paired_node(self.b, "B", croc))
        store = target.agent.store
        downloads = target.agent.download_dir
        fixture = self.root / "split.bin"
        fixture.write_bytes(b"Paired capacity fixture")
        size = fixture.stat().st_size
        job_id = sender.post("/api/jobs", {"path": str(fixture), "target_device_ids": [self.b.identity.device_id]})[
            "job_id"]
        offer_id = nodes.wait(lambda: self.offer(recipient))["offer_id"]
        usage = shutil.disk_usage(downloads)
        actual_lstat = Path.lstat
        free = {downloads: size - 1, store.jobs: size * 5}

        def lstat(path):
            info = actual_lstat(path)
            if path == downloads:
                return Mock(wraps=info, st_dev=info.st_dev + 1, st_mode=info.st_mode,
                            st_file_attributes=getattr(info, "st_file_attributes", 0))
            return info

        def disk_usage(path):
            return usage._replace(free=free.get(path, usage.free))

        with patch.object(Path, "lstat", lstat), patch.object(shutil, "disk_usage", disk_usage):
            space = self.offer(recipient, offer_id).get("space")
            self.assertIsNotNone(space)
            self.assertEqual(space["location"], str(downloads))
            self.assertFalse(space["sufficient"])
            self.assertCountEqual(space["volumes"], [
                {"required_bytes": size, "free_bytes": size - 1},
                {"required_bytes": size, "free_bytes": size * 5},
            ])
            self.check_blocked_offer(recipient, store, job_id, offer_id)
            free[downloads], free[store.jobs] = size * 5, size - 1
            self.check_blocked_offer(recipient, store, job_id, offer_id)
            with closing(source.agent.runtime.connect()) as db:
                self.assertEqual(db.execute("SELECT state FROM offers WHERE offer_id = ?", (offer_id,)).fetchone()[0],
                                 "PENDING")
                self.assertEqual(db.execute("SELECT count(*) FROM assignments WHERE job_id = ?",
                                            (job_id,)).fetchone()[0], 0)
            free[store.jobs] = size
            self.assertTrue(self.offer(recipient, offer_id)["space"]["sufficient"])
            recipient.post(f"/api/offers/{offer_id}/decision", {"decision": "ACCEPT", "allow_forward": False})
        self.assertEqual(store.local_job(job_id)["consent"], "ACCEPT")


class ReceiveSpaceVolumeTests(unittest.TestCase):
    """Unit-level volume arithmetic: one payload per volume the store and the destination share."""

    def space(self, size, devices, free):
        from ratatoss import receive_capacity

        batches, destination = Path("batches"), Path("destination")

        def check_path(path, directory=False):
            return Mock(st_dev=devices[path])

        with patch.object(receive_capacity, "check_path", check_path), \
                patch.object(receive_capacity.shutil, "disk_usage", lambda path: Mock(free=free[path])):
            return receive_capacity.receive_space(size, batches, destination)

    def test_same_volume_needs_two_payloads(self):
        b, d = Path("batches"), Path("destination")
        for free, sufficient in ((199, False), (200, True)):
            result = self.space(100, {b: 1, d: 1}, {b: free, d: free})
            self.assertEqual(result["volumes"], [{"required_bytes": 200, "free_bytes": free}])
            self.assertIs(result["sufficient"], sufficient)

    def test_different_volumes_need_one_payload_each(self):
        b, d = Path("batches"), Path("destination")
        result = self.space(100, {b: 1, d: 2}, {b: 100, d: 99})
        self.assertEqual(result["volumes"], [{"required_bytes": 100, "free_bytes": 100},
                                             {"required_bytes": 100, "free_bytes": 99}])
        self.assertFalse(result["sufficient"])
        self.assertTrue(self.space(100, {b: 1, d: 2}, {b: 100, d: 100})["sufficient"])

    def test_unreadable_capacity_is_unknown_not_sufficient(self):
        b, d = Path("batches"), Path("destination")
        self.assertIsNone(self.space(-1, {b: 1, d: 1}, {b: 10, d: 10}))
        self.assertIsNone(self.space(True, {b: 1, d: 1}, {b: 10, d: 10}))
