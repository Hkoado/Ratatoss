"""Issue #156 outage checks. Network failures are isolated to loopback."""
import asyncio
import base64
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ratatoss.controller_client import ControllerUnavailable
from ratatoss.link import DERP_MAP_CACHE_NAME, LinkSidecar
from ratatoss.paired_node import PairedNode
from ratatoss.store import NodeStore
from ratatoss.transport import Batch, CrocAdapter, CrocError, RelayProfile
from test_node_agent import Browser, NodeServer, wait
import test_paired_transfer
from test_pairing import Fixture


def cache_unreachable_derp(root, regions, port):
    derp_map = {"Regions": {str(region): {
        "RegionID": region, "RegionCode": "lab", "RegionName": "Lab",
        "Nodes": [{"Name": "lab1", "RegionID": region, "HostName": "127.0.0.1",
                   "IPv4": "127.0.0.1", "IPv6": "none", "DERPPort": port, "STUNPort": -1}],
    } for region in regions}}
    (root / DERP_MAP_CACHE_NAME).write_text(json.dumps({
        "https://tailcat.dev/derpmap.json": {
            "data": base64.b64encode(json.dumps(derp_map).encode()).decode(),
            "etag": "", "stored_at": datetime.now(timezone.utc).isoformat(),
        },
    }), encoding="utf-8")


class OutageTests(Fixture):
    paired_adapters = test_paired_transfer.PairedTransferTests.paired_adapters
    paired_node = test_paired_transfer.PairedTransferTests.paired_node

    def start_pair(self):
        croc = self.paired_adapters()
        source = NodeServer(lambda: self.paired_node(self.a, "A", croc))
        self.addCleanup(source.close)
        target = NodeServer(lambda: self.paired_node(self.b, "B", croc))
        self.addCleanup(target.close)
        a, b = Browser(source.port).open(), Browser(target.port).open()
        sample = self.root / "synthetic.bin"
        sample.write_bytes(b"test payload")
        return source, target, a, b, sample

    def create_job(self, a, b, sample):
        job = a.post("/api/jobs", {
            "path": str(sample), "target_device_ids": [self.b.identity.device_id],
        })["job_id"]
        offers = wait(lambda: b.state()["offers"])
        b.post(f"/api/offers/{offers[0]['offer_id']}/decision", {"decision": "ACCEPT", "allow_forward": False})
        return job

    def rendered_message(self, port, message):
        executable = os.environ.get("RATATOSS_TEST_CHROMIUM")
        if executable:
            from playwright.sync_api import expect, sync_playwright
            with sync_playwright() as playwright, playwright.chromium.launch(executable_path=executable) as chrome:
                page = chrome.new_page()
                page.goto(f"http://127.0.0.1:{port}/#tien-do")
                expect(page.locator("body")).to_contain_text(message)

    def test_croc_failure_releases_slot_and_source_ui_names_rendezvous(self):
        source, target, a, b, sample = self.start_pair()
        attempted = []

        class Unreachable:
            async def send(self, *_args, **_kwargs):
                attempted.append(True)
                raise CrocError("CROC_RENDEZVOUS_UNREACHABLE")

        source.agent.source.adapters = lambda _: Unreachable()
        job_id = self.create_job(a, b, sample)
        wait(lambda: attempted)
        view = wait(lambda: next((job for job in a.state()["jobs"] if job["job_id"] == job_id
                                 and job["error"] == "CROC_RENDEZVOUS_UNREACHABLE"), None), timeout=5)
        self.assertFalse(view["progress"]["file_verified"])
        self.assertFalse((target.agent.download_dir / sample.name).exists())
        wait(lambda: a.state()["device"]["tx_active"] == 0, timeout=5)
        self.rendered_message(source.port, "Không tới được máy chủ trung gian của Croc.")

    def test_real_control_timeout_reports_blocked_derp_then_recovers(self):
        source, target, a, b, sample = self.start_pair()
        delegate = source.agent.source.adapters("direct")
        entered, release = threading.Event(), threading.Event()

        class HeldSender:
            async def send(self, *args, **kwargs):
                entered.set()
                while not release.is_set():
                    await asyncio.sleep(0.05)
                return await delegate.send(*args, **kwargs)

        source.agent.source.adapters = lambda _: HeldSender()
        try:
            job_id = self.create_job(a, b, sample)
            wait(entered.is_set, timeout=10)
            with socket.socket() as unreachable:
                unreachable.bind(("127.0.0.1", 0))
                address = unreachable.getsockname()
                link = self.b._link()
                with patch.object(link, "dial", return_value=address), \
                     patch.object(link, "derp_unreachable", return_value=True, create=True):
                    def outage():
                        state = b.state()
                        return next((job for job in state["jobs"] if job["job_id"] == job_id
                                     and job["error"] == "DERP_UNREACHABLE"), None)

                    view = wait(outage, timeout=6)
                    self.assertEqual(view["progress"]["connection"], "controller_offline")
                    wait(lambda: b.state()["device"]["error"] == "DERP_UNREACHABLE", timeout=6)
                    self.rendered_message(target.port, "Không tới được máy chủ trung gian DERP.")
                wait(lambda: b.state()["device"]["error"] is None, timeout=6)
        finally:
            release.set()
        wait(lambda: any(job["job_id"] == job_id and job["progress"]["file_verified"]
                         for job in b.state()["jobs"]), timeout=12)

    @unittest.skipUnless(os.environ.get("RATATOSS_TEST_OUTAGE_LINK"), "Pinned ratatoss-link not configured")
    def test_pinned_sidecar_fails_control_when_its_cached_derp_server_is_blocked(self):
        self.paired_adapters()
        regions = (self.a.identity.derp_home_region, self.b.identity.derp_home_region)
        with socket.socket() as unreachable, NodeStore(self.a.data_dir) as store:
            unreachable.bind(("127.0.0.1", 0))
            cache_unreachable_derp(store.root, regions, unreachable.getsockname()[1])
            with LinkSidecar(Path(os.environ["RATATOSS_TEST_OUTAGE_LINK"]),
                             self.a.identity, store.root) as sidecar:
                node = PairedNode(store, self.a, {}, lambda _: None)
                member = node.pair(self.b.identity.device_id)
                with patch.object(self.a, "_link", return_value=sidecar):
                    started = time.monotonic()
                    with self.assertRaises(ControllerUnavailable) as failure:
                        node.remote_client(member, uuid4().hex).get("/v1/offers")
                    self.assertLess(time.monotonic() - started, 8)
                    self.assertEqual(getattr(failure.exception, "code", None), "DERP_UNREACHABLE")


@unittest.skipUnless(os.environ.get("RATATOSS_TEST_OUTAGE_CROC"), "Pinned Croc not configured")
class CrocBinaryOutageTests(unittest.TestCase):
    def test_pinned_croc_rejects_unreachable_rendezvous_on_tx_and_rx(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            root = Path(folder).resolve()
            (root / "worker").mkdir()
            adapter = CrocAdapter(Path(os.environ["RATATOSS_TEST_OUTAGE_CROC"]), root / "worker",
                                  RelayProfile(f"127.0.0.1:{endpoint.getsockname()[1]}", None,
                                               1000000, 100, 100, 100, transport="derp", direct_only=True))
            sample = root / "synthetic.bin"
            sample.write_bytes(b"test payload")
            for role in ("send", "receive"):
                with self.subTest(role=role), self.assertRaises(CrocError) as failure:
                    batch = Batch(uuid4(), 12, hashlib.sha256(b"test payload").hexdigest())
                    asyncio.run(getattr(adapter, role)(
                        sample if role == "send" else root / "partial.bin",
                        "123-" + uuid4().hex, batch=batch, timeout=10, lease_deadline=time.monotonic() + 12,
                    ))
                self.assertEqual(failure.exception.code, "CROC_RENDEZVOUS_UNREACHABLE")
                self.assertFalse((root / "partial.bin").exists())

    def test_pinned_croc_reports_unreachable_rendezvous_for_group(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            root = Path(folder).resolve()
            work = root / "worker"
            work.mkdir()
            adapter = CrocAdapter(Path(os.environ["RATATOSS_TEST_OUTAGE_CROC"]), work,
                                  RelayProfile(f"127.0.0.1:{endpoint.getsockname()[1]}", None,
                                               1000000, 100, 100, 100, transport="derp", direct_only=True),
                                  measure_route=True)
            payload = b"synthetic batch"
            batches = [Batch(uuid4(), len(payload), hashlib.sha256(payload).hexdigest()) for _ in range(2)]
            uploads = [(batch, root / f"input-{index}.bin") for index, batch in enumerate(batches)]
            destinations = [(batch, root / f"output-{index}.bin") for index, batch in enumerate(batches)]
            for _, path in uploads:
                path.write_bytes(payload)

            async def unexpected_checkpoint(*args, **kwargs):
                self.fail("Unreachable rendezvous must not yield a checkpoint")

            for role, items in (("send_batches", uploads), ("receive_batches", destinations)):
                options = {"on_received": unexpected_checkpoint} if role == "receive_batches" else {}
                with self.subTest(role=role), self.assertRaises(CrocError) as failure:
                    asyncio.run(getattr(adapter, role)(
                        items, "123-" + uuid4().hex, timeout=10, lease_deadline=time.monotonic() + 12,
                        **options,
                    ))
                self.assertEqual(failure.exception.code, "CROC_RENDEZVOUS_UNREACHABLE")
            self.assertTrue(all(not path.exists() for _, path in destinations))
