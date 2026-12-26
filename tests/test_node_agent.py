"""Node agent, loopback API and controller over real HTTP and SQLite.

Croc is replaced by a synthetic adapter that hands each batch from TX to RX by
session code. Every other layer is the production code: NodeStore on disk, the
controller service with its scheduler, and the Node's local API with CSRF.
"""

import asyncio
import hashlib
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch
from uuid import uuid4

import uvicorn

import test_controller_pairing as pairing_tests
from ratatoss.__main__ import prepare_node
from ratatoss.agent import NodeAgent, free_destination, safe_file_name
from ratatoss.app import create_app
from ratatoss.controller import issue_enrollment_code
from ratatoss.controller.config import ControllerConfig
from ratatoss.controller.leases import LeaseProfile
from ratatoss.controller.runtime import ControllerRuntime, wall_clock_ms
from ratatoss.controller.schedule import FixedSchedule, issue_assignments
from ratatoss.controller.service import create_service
from ratatoss.controller_client import ControllerClient, ControllerError
from ratatoss.database import open_database
from ratatoss.node_config import CREDENTIALS_NAME, LinkBudget, NodeConfig, load_credentials
from ratatoss.settings import NodeSettings
from ratatoss.store import NodeStore
from ratatoss.transport import CrocError

LINK = "loopback"
RELAY = "wan-relay"
BUDGET = LinkBudget(100_000_000, 200, 200, 200, 60_000)
PROFILE = LeaseProfile(100_000_000, 2200, 200, 200, 75_000, 75_000)
PIECE, BATCH = 1024, 4096


class FakeCroc:
    """Synthetic data path shared by all Nodes of one test, safe across threads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.payloads: dict[str, bytes] = {}
        self.codes: set[str] = set()
        self.spawns = Counter()
        self.running = Counter()
        self.peak = Counter()

    def node(self, name: str):
        return _FakeAdapter(self, name)

    def _enter(self, name, role, code):
        with self.lock:
            self.codes.add(code)
            self.spawns[name, role] += 1
            self.running[name, role] += 1
            self.peak[name, role] = max(self.peak[name, role], self.running[name, role])

    def _leave(self, name, role):
        with self.lock:
            self.running[name, role] -= 1


class _FakeAdapter:
    def __init__(self, lab: FakeCroc, name: str):
        self.lab = lab
        self.name = name

    async def send(self, source, session_code, *, batch, timeout, lease_deadline, remaining_setup_ms=None):
        self.lab._enter(self.name, "TX", session_code)
        try:
            data = Path(source).read_bytes()
            if len(data) != batch.size or hashlib.sha256(data).hexdigest() != batch.sha256:
                raise CrocError("CORRUPT")
            with self.lab.lock:
                self.lab.payloads[session_code] = data
            await asyncio.sleep(0.05)
        finally:
            self.lab._leave(self.name, "TX")

    async def receive(self, destination, session_code, *, batch, timeout, lease_deadline,
                      remaining_setup_ms=None):
        self.lab._enter(self.name, "RX", session_code)
        try:
            deadline = min(time.monotonic() + timeout, lease_deadline)
            while True:
                with self.lab.lock:
                    data = self.lab.payloads.pop(session_code, None)
                if data is not None:
                    break
                if time.monotonic() >= deadline:
                    raise CrocError("TRANSPORT_TIMEOUT")
                await asyncio.sleep(0.01)
            if hashlib.sha256(data).hexdigest() != batch.sha256:
                raise CrocError("CORRUPT")
            with open(destination, "xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        finally:
            self.lab._leave(self.name, "RX")


class Lab(unittest.TestCase):
    """Controller service on loopback with a mutable topology."""

    # Links the controller treats as relays. Synthetic test links are direct.
    controller_relay_links = frozenset()

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.db_path = self.root / "controller.sqlite3"
        self.db = open_database(self.db_path, "controller")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.routes = {}
        self.runtime = ControllerRuntime(self.db_path, self.config())
        app = create_service(self.runtime, pair_code_key=pairing_tests.CODE_KEY, tick_seconds=0.05)
        self.controller = pairing_tests.ControllerServer(self.db_path, wall_clock_ms, app=app)
        self.addCleanup(self.controller.close)
        self.croc = FakeCroc()

    def config(self, lan_peers=None, relay_routes=None, relay_links=None):
        relay_routes = relay_routes or {}
        relay_links = self.controller_relay_links if relay_links is None else relay_links
        return ControllerConfig(
            FixedSchedule(self.routes, {LINK: 4, RELAY: 4}, 4, lan_peers=lan_peers,
                          relay_links=frozenset(relay_links) | set(relay_routes.values()),
                          relay_routes=relay_routes),
            {LINK: PROFILE, RELAY: PROFILE},
        )

    def client(self):
        return ControllerClient(f"http://127.0.0.1:{self.controller.port}", allow_http=True)

    def enrollment_code(self):
        return issue_enrollment_code(self.db, now_ms=wall_clock_ms())

    def agent(self, name, **options):
        data = self.root / name
        store = NodeStore(data)
        self.addCleanup(store.close)
        downloads = self.root / f"downloads-{name}"
        downloads.mkdir()
        defaults = dict(
            adapters=lambda link: self.croc.node(name) if link in (LINK, RELAY) else None,
            budgets={LINK: BUDGET, RELAY: BUDGET}, relay_links=frozenset({RELAY}),
            rx_slots=1, tx_slots=1, download_dir=downloads,
            max_source_bytes=1 << 20, heartbeat_s=0.2, poll_s=0.05, status_s=0.2,
            piece_size=PIECE, batch_size=BATCH,
        )
        defaults.update(options)
        return NodeAgent(store, self.client(), **defaults)

    def source_file(self, size):
        directory = self.root / "source"
        directory.mkdir(exist_ok=True)
        path = directory / "demo.bin"
        path.write_bytes(os.urandom(size))
        return path

    def connect(self, a, b):
        """Open, claim and confirm a pair with the agents' controller clients."""
        opened = a.client.post("/v1/pairs", key=str(uuid4()))
        b.client.post("/v1/pairs/claim", {"pair_code": opened["pair_code"]}, key=str(uuid4()))
        for side in (a, b):
            side.client.post(f"/v1/pairs/{opened['pair_id']}/decision", {"decision": "CONFIRM"},
                             key=str(uuid4()))

    def row(self, sql, parameters=()):
        return self.db.execute(sql, parameters).fetchone()


async def drive(agents, until, *, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for agent in agents:
            await agent.tick()
        if until():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Condition not reached before the deadline")


class EnrolledLab(Lab):
    async def enrolled(self, *names, **options):
        agents = []
        for name in names:
            agent = self.agent(name, **options.get(name, {}))
            await agent.enroll(self.enrollment_code(), name.upper())
            agents.append(agent)
        return agents


class AgentFlowTests(EnrolledLab):
    def test_rx_waits_for_local_consent_and_never_spawns_for_unknown_jobs(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            source = self.source_file(BATCH + 7)
            created = await a.create_job(source, [b.credentials.device_id])
            job_id = created["job_id"]
            await drive([a, b], lambda: job_id in a.reconciled)
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            self.assertIsNone(self.row("SELECT 1 FROM assignments"))
            # Accept at the controller without the agent: the Node has no local consent.
            offer = b.offers[0]
            detail = b.client.get(f"/v1/offers/{offer['offer_id']}")
            b.client.post(f"/v1/offers/{offer['offer_id']}/decision", {
                "decision": "ACCEPT", "manifest_sha256": detail["manifest_sha256"], "allow_forward": False,
            }, key=str(uuid4()))
            b.client.post(f"/v1/jobs/{job_id}/reconcile", {
                "boot_id": b.store.boot_id, "verified_batch_ids": [],
            }, key=str(uuid4()))
            await drive([a, b], lambda: self.row(
                "SELECT 1 FROM audit WHERE result_code = 'NO_SLOT'") is not None)
            self.assertEqual(self.croc.spawns["b", "RX"], 0)
            self.assertIsNone(b.store.local_job(job_id))

        asyncio.run(scenario())

    def test_publish_retry_waits_for_job_creation_already_in_flight(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            request = a.client.request
            replied = threading.Event()
            release = threading.Event()
            publications = []

            def hold_publish_reply(method, path, **kwargs):
                is_publication = method == "POST" and path == "/v1/jobs"
                if is_publication:
                    publications.append(path)
                response = request(method, path, **kwargs)
                if is_publication and not replied.is_set():
                    replied.set()
                    if not release.wait(timeout=10):
                        raise RuntimeError("Job publication reply was not released")
                return response

            a.client.request = hold_publish_reply
            create = asyncio.create_task(a.create_job(self.source_file(BATCH), [b.credentials.device_id]))
            try:
                self.assertTrue(await asyncio.to_thread(replied.wait, 5))
                retry = asyncio.create_task(a._publish_pending())
                await asyncio.sleep(0)
            finally:
                release.set()
            created, _ = await asyncio.gather(create, retry)
            self.assertTrue(created["published"])
            self.assertEqual(publications, ["/v1/jobs"])
            self.assertEqual(self.row("SELECT count(*) FROM jobs")[0], 1)

        asyncio.run(scenario())

    def test_node_blocks_relay_from_legacy_controller_after_offer_acceptance(self):
        def unexpected_adapter(_link):
            self.fail("An unapproved relay must not initialize the adapter")

        async def scenario():
            a, b = await self.enrolled("a", "b", b={
                # The legacy controller treats LINK as direct, the Node knows it relays.
                "relay_links": frozenset({LINK}), "adapters": unexpected_adapter,
            })
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            await drive([a, b], lambda: self.row(
                "SELECT 1 FROM audit WHERE result_code = 'NO_SLOT'") is not None)
            self.assertEqual(self.row("SELECT state FROM offers")[0], "ACCEPTED")
            self.assertEqual(self.croc.spawns["b", "RX"], 0)
            self.assertEqual(self.croc.spawns["a", "TX"], 0)

        asyncio.run(scenario())

    def test_ready_delay_that_exhausts_receiver_lease_fails_before_croc_starts(self):
        async def scenario():
            offset = [0.0]
            a, b = await self.enrolled("a", "b", b={"clock": lambda: time.monotonic() + offset[0]})
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            request = b.client.request

            def slow_ready(method, path, **kwargs):
                response = request(method, path, **kwargs)
                if path.endswith("/ready"):
                    offset[0] += PROFILE.lease_ms / 1000  # The reply arrived as the lease ran out.
                return response

            b.client.request = slow_ready
            created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            job_id = created["job_id"]
            await drive([a, b], lambda: job_id in a.reconciled
                        and any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            # Only the receiver's ready reply is delayed. Drive it through failure
            # before the sender polls the code already issued by the controller.
            await drive([b], lambda: self.row(
                "SELECT 1 FROM audit WHERE result_code = 'TRANSPORT_TIMEOUT'") is not None)
            self.assertEqual(self.croc.spawns["b", "RX"], 0)
            with closing(sqlite3.connect(b.store.root / "node.sqlite3")) as db:
                attempt = db.execute("SELECT state FROM local_attempts").fetchone()
            self.assertEqual(attempt[0], "FAILED")
            self.assertEqual(b.store.local_job(job_id)["inventory"], ())

        asyncio.run(scenario())

    def test_poll_delay_that_exhausts_sender_lease_fails_before_croc_starts(self):
        async def scenario():
            offset = [0.0]
            a, b = await self.enrolled("a", "b", a={"clock": lambda: time.monotonic() + offset[0]})
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            request = a.client.request

            def slow_poll(method, path, **kwargs):
                response = request(method, path, **kwargs)
                if path == "/v1/devices/me/assignments" and any(
                    assignment.get("croc_code") for assignment in response.body["assignments"]
                ):
                    offset[0] += PROFILE.lease_ms / 1000
                return response

            a.client.request = slow_poll
            await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            await drive([a, b], lambda: self.row(
                "SELECT 1 FROM audit WHERE result_code = 'TRANSPORT_TIMEOUT'") is not None)
            self.assertGreaterEqual(offset[0], PROFILE.lease_ms / 1000)
            self.assertEqual(self.croc.spawns["a", "TX"], 0)

        asyncio.run(scenario())

    def test_zero_rx_slots_disable_receiving(self):
        async def scenario():
            a, b = await self.enrolled("a", "b", b={"rx_slots": 0})
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                for agent in (a, b):
                    await agent.tick()
                await asyncio.sleep(0.05)
            self.assertIsNone(self.row("SELECT 1 FROM assignments"))
            self.assertEqual(self.row("SELECT rx_free FROM devices WHERE device_id = ?",
                                      (b.credentials.device_id,))[0], 0)

        asyncio.run(scenario())

    def test_sender_does_not_restart_a_running_assignment_while_receiver_verifies(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            entered = threading.Event()
            release = threading.Event()
            commit = b.store.commit_receive

            def hold_commit(*args):
                entered.set()
                if not release.wait(timeout=15):
                    raise RuntimeError("Receiver verification was not released")
                return commit(*args)

            b.store.commit_receive = hold_commit
            created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            try:
                await drive([a, b], entered.is_set)
                await asyncio.gather(*(w.task for w in a.workers.values() if w.task is not None))
                self.assertEqual(self.row("SELECT state FROM assignments")[0], "RUNNING")
                await a.tick()
                await asyncio.gather(*(w.task for w in a.workers.values() if w.task is not None))
                self.assertEqual(self.croc.spawns["a", "TX"], 1)
            finally:
                release.set()
            await drive([a, b], lambda: self.row("SELECT state FROM jobs WHERE job_id=?",
                                                (created["job_id"],))[0] == "COMPLETE")

        asyncio.run(scenario())

    def test_tampered_offer_manifest_blocks_consent(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            created = await a.create_job(self.source_file(BATCH + 1), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            request = b.client.request

            def tampered(method, path, **kwargs):
                response = request(method, path, **kwargs)
                if method == "GET" and path.startswith("/v1/offers/"):
                    body = dict(response.body)
                    body["manifest_sha256"] = "0" * 64
                    raw = json.dumps(body).encode()
                    return type(response)(response.status, body, raw)
                return response

            b.client.request = tampered
            with self.assertRaises(Exception) as caught:
                await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            self.assertEqual(caught.exception.code, "MANIFEST_DIGEST_MISMATCH")
            self.assertIsNone(b.store.local_job(created["job_id"]))
            self.assertEqual(self.row("SELECT state FROM offers")[0], "PENDING")

        asyncio.run(scenario())

    def test_withdraw_blocks_local_receive_before_the_controller_call(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            offer_id = b.offers[0]["offer_id"]
            await b.decide_offer(offer_id, "ACCEPT", True)
            self.assertEqual(b.store.local_job(created["job_id"])["consent"], "ACCEPT")
            await b.withdraw_offer(offer_id)
            local = b.store.local_job(created["job_id"])
            self.assertEqual((local["consent"], local["allow_forward"]), ("WITHDRAW", False))
            self.assertEqual(self.row("SELECT state FROM offers")[0], "WITHDRAWN")
            with self.assertRaises(Exception):
                b.store.begin_receive(created["job_id"], 0, str(uuid4()))

        asyncio.run(scenario())

    def test_controller_restart_requires_reconcile_before_new_assignments(self):
        async def scenario():
            a, b = await self.enrolled("a", "b")
            self.connect(a, b)
            await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: bool(a.reconciled))

            def member():
                return tuple(self.row(
                    "SELECT m.reconciled_epoch, d.connection_epoch FROM job_members m "
                    "JOIN devices d USING (device_id) WHERE device_id = ?", (a.credentials.device_id,)))

            before = member()
            self.assertEqual(before[0], before[1])
            self.runtime.startup()  # Clears boot IDs as a controller restart would.
            a._next_heartbeat = 0
            await drive([a], lambda: member()[1] > before[1] and member()[0] == member()[1])

        asyncio.run(scenario())


class RelayDispatchTests(Lab):
    controller_relay_links = frozenset({LINK})

    def test_offer_acceptance_cannot_issue_relay_lease_or_unlock_existing_assignment(self):
        async def scenario():
            a, b = (self.agent(name) for name in ("a", "b"))
            for agent, name in ((a, "A"), (b, "B")):
                await agent.enroll(self.enrollment_code(), name)
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = LINK
            created = await a.create_job(self.source_file(BATCH), [b.credentials.device_id])
            await drive([a, b], lambda: any(o["state"] == "PENDING" for o in b.offers))
            await b.decide_offer(b.offers[0]["offer_id"], "ACCEPT", False)
            await drive([a, b], lambda: created["job_id"] in a.reconciled & b.reconciled)
            self.assertEqual(self.row("SELECT state FROM offers")[0], "ACCEPTED")
            self.assertEqual(self.runtime.tick(), [])
            self.assertIsNone(self.row("SELECT 1 FROM assignments"))

            # Simulate an assignment already persisted by an older scheduler.
            with self.runtime.transaction() as registry:
                assignment_id, = issue_assignments(
                    registry, replace(self.runtime.config.schedule, relay_links=frozenset()),
                    self.runtime.config.lease_profiles,
                )
            self.assertEqual(b.client.get("/v1/devices/me/assignments")["assignments"], [])
            with self.assertRaises(ControllerError) as denied:
                b.client.post(f"/v1/assignments/{assignment_id}/ready", key=str(uuid4()))
            self.assertEqual(denied.exception.status, 409)
            self.assertEqual(self.row("SELECT state FROM assignments")[0], "OFFERED")
            self.assertEqual(self.croc.spawns["b", "RX"], 0)

        asyncio.run(scenario())


class NodeServer:
    """Serve one Node app with its agent on an ephemeral loopback port."""

    def __init__(self, make_agent):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        self.port = listener.getsockname()[1]
        self.agent = make_agent()
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(self.port, self.agent), log_level="warning", access_log=False, ws="none",
            lifespan="on",
        ))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [listener]}, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError("Node test server did not start")
            time.sleep(0.01)

    def close(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


class Browser:
    """A tab: one session cookie and CSRF token against one Node."""

    def __init__(self, port):
        self.port = port
        self.cookie = None
        self.csrf = None

    def request(self, method, path, body=None, *, origin=True, csrf=True, cookie=True, extra_headers=None):
        headers = dict(extra_headers or {})
        if origin:
            headers["Origin"] = f"http://127.0.0.1:{self.port}"
        if csrf and self.csrf:
            headers["X-Ratatoss-CSRF"] = self.csrf
        if cookie and self.cookie:
            headers["Cookie"] = self.cookie
        payload = body
        if isinstance(body, bytes):
            headers["Content-Type"] = "application/octet-stream"
        elif body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as connection:
            connection.request(method, path, body=payload, headers=headers)
            response = connection.getresponse()
            data = response.read()
            content = json.loads(data) if data and response.getheader("content-type", "").startswith(
                "application/json") else data
            return response.status, content, response

    def open(self):
        status, body, response = self.request("GET", "/api/session")
        assert status == 200
        self.cookie = response.getheader("set-cookie").split(";", 1)[0]
        self.csrf = body["csrf_token"]
        return self

    def post(self, path, body=None, want=200):
        status, result, _ = self.request("POST", path, body)
        if status != want:
            raise AssertionError(f"{path}: {status} {result}")
        return result

    def state(self):
        status, body, _ = self.request("GET", "/api/state")
        assert status == 200, body
        return body


def wait(condition, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("Condition not reached before the deadline")


class EndToEndTests(Lab):
    def node(self, name, **options):
        server = NodeServer(lambda: self.agent(name, **options))
        self.addCleanup(server.close)
        return server, Browser(server.port).open()

    def pair(self, first, second):
        (_, a), (_, b) = first, second
        opened = a.post("/api/pairs")
        b.post("/api/pairs/claim", {"pair_code": opened["pair_code"]})
        def claimed_view(browser):
            return next((p for p in browser.state()["pairs"]
                         if p["pair_id"] == opened["pair_id"] and p["state"] == "CLAIMED"), None)

        mine = wait(lambda: claimed_view(a))
        claimed = wait(lambda: claimed_view(b))
        self.assertEqual(claimed["comparison_code"], mine["comparison_code"])
        a.post(f"/api/pairs/{opened['pair_id']}/decision", {"decision": "CONFIRM"})
        b.post(f"/api/pairs/{opened['pair_id']}/decision", {"decision": "CONFIRM"})

    def test_three_nodes_enroll_pair_send_and_forward_through_the_local_api(self):
        nodes = {name: self.node(name, max_source_bytes=3 * BATCH + 100) for name in ("a", "b", "c")}
        ids = {}
        for name, (server, browser) in nodes.items():
            result = browser.post("/api/enroll", {"enrollment_code": self.enrollment_code(),
                                                  "display_name": f"Node {name.upper()}"})
            ids[name] = result["device_id"]
        self.pair(nodes["a"], nodes["b"])
        self.pair(nodes["a"], nodes["c"])
        self.pair(nodes["b"], nodes["c"])
        a, b, c = (nodes[name][1] for name in "abc")
        def active_peers():
            return {p["peer_device_id"] for p in a.state()["pairs"] if p["state"] == "ACTIVE"}

        wait(lambda: active_peers() == {ids["b"], ids["c"]})

        for source, target in (("a", "b"), ("b", "c"), ("c", "b")):
            self.routes[ids[source], ids[target]] = LINK
        self.runtime.config = self.config(lan_peers=(ids["b"], ids["c"]))

        filename = "tệp thử.bin"
        payload = self.source_file(3 * BATCH + 100).read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        headers = {"X-Ratatoss-File-Name": quote(filename),
                   "X-Ratatoss-Targets": json.dumps([ids["b"], ids["c"]])}
        status, _, _ = a.request("POST", "/api/jobs/upload", payload, csrf=False, extra_headers=headers)
        self.assertEqual(status, 403)
        invalid = headers | {"X-Ratatoss-File-Name": "..%2Fdemo.bin"}
        status, _, _ = a.request("POST", "/api/jobs/upload", payload, extra_headers=invalid)
        self.assertEqual(status, 400)
        status, error, _ = a.request("POST", "/api/jobs/upload", payload + b"!", extra_headers=headers)
        self.assertEqual((status, error["error"]["code"]), (413, "SOURCE_TOO_LARGE"))
        status, created, _ = a.request("POST", "/api/jobs/upload", payload, extra_headers=headers)
        self.assertEqual(status, 200, created)
        self.assertEqual(list((self.root / "a").glob(".upload-*")), [])
        self.assertTrue(created["published"])
        job_id = created["job_id"]

        for browser, forward in ((b, True), (c, False)):
            offer = wait(lambda: next((o for o in browser.state()["offers"] if o["state"] == "PENDING"), None))
            self.assertEqual((offer["file_name"], offer["size_bytes"], offer["source_name"]),
                             (filename, len(payload), "Node A"))
            browser.post(f"/api/offers/{offer['offer_id']}/decision",
                         {"decision": "ACCEPT", "allow_forward": forward})

        # Require a real B-to-C hop before enabling the source fallback. Otherwise
        # the source can finish all four tiny batches while B's TX slot is busy.
        wait(lambda: self.row("SELECT 1 FROM assignments WHERE job_id = ? AND source_device_id = ? "
                              "AND target_device_id = ? AND state = 'ACKED'", (job_id, ids["b"], ids["c"])))
        self.routes[ids["a"], ids["c"]] = LINK

        def done(browser):
            jobs = [job for job in browser.state()["jobs"] if job["job_id"] == job_id]
            return jobs and jobs[0]["progress"]["file_verified"] and jobs[0]["progress"]["receipt"] == "sent"

        wait(lambda: done(b) and done(c), timeout=30)
        for name in "bc":
            delivered = self.root / f"downloads-{name}" / filename
            self.assertEqual(hashlib.sha256(delivered.read_bytes()).hexdigest(), digest)
        wait(lambda: self.row("SELECT state FROM jobs WHERE job_id = ?", (job_id,))[0] == "COMPLETE")
        source_view = wait(lambda: next((job for job in a.state()["jobs"] if job["job_id"] == job_id
                                         and job["progress"]["outcome"] == "complete"), None))
        self.assertEqual(source_view["progress"]["verified_bytes"], len(payload))
        # The source keeps progress apart for each target.
        per_target = {target["device_id"]: target for target in source_view["targets"]}
        self.assertEqual(set(per_target), {ids["b"], ids["c"]})
        for target in per_target.values():
            self.assertEqual((target["progress"]["verified_bytes"], target["progress"]["outcome"],
                              target["relay"]), (len(payload), "complete", None))

        self.assertEqual(self.row("SELECT count(*) FROM assignments WHERE source_device_id = ? "
                                  "AND state = 'ACKED'", (ids["c"],))[0], 0)
        for name in "abc":
            self.assertLessEqual(self.croc.peak[name, "RX"], 1)
            self.assertLessEqual(self.croc.peak[name, "TX"], 1)

        # Closing the tab does not stop the Node: a new session sees the same result.
        reopened = Browser(nodes["c"][0].port).open()
        self.assertNotEqual(reopened.cookie, c.cookie)
        job = next(job for job in reopened.state()["jobs"] if job["job_id"] == job_id)
        self.assertTrue(job["progress"]["file_verified"])
        self.assertEqual(job["progress"]["location"], str(self.root / "downloads-c" / filename))

        # The UI never sees device tokens or Croc session codes.
        secrets = set(self.croc.codes)
        for name in "abc":
            secrets.add(load_credentials(self.root / name).device_token)
        for _, browser in nodes.values():
            text = json.dumps(browser.state())
            self.assertFalse([secret for secret in secrets if secret in text])
        for name in "abc":
            mode = (self.root / name / CREDENTIALS_NAME).stat().st_mode & 0o777
            if os.name != "nt":
                self.assertEqual(mode, 0o600)


    def test_source_shows_offer_states_while_job_remains_open(self):
        nodes = {name: self.node(name) for name in "abcd"}
        ids = {name: tab.post("/api/enroll", {"enrollment_code": self.enrollment_code(),
                                             "display_name": name.upper()})["device_id"]
               for name, (_, tab) in nodes.items()}
        for name in "bcd":
            self.pair(nodes["a"], nodes[name])
        a, b, c, d = (nodes[name][1] for name in "abcd")

        page = None
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            pass
        else:
            playwright = self.enterContext(sync_playwright())
            browser = self.enterContext(playwright.chromium.launch(
                executable_path=os.environ.get("RATATOSS_TEST_CHROMIUM")))
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{a.port}/#tien-do")

        fixture = self.source_file(30)

        def submit(*names):
            return a.post("/api/jobs", {"path": str(fixture), "target_device_ids": [ids[name] for name in names]})

        def decide(tab, decision):
            offer = wait(lambda: next((offer for offer in tab.state()["offers"] if offer["state"] == "PENDING"), None))
            tab.post(f"/api/offers/{offer['offer_id']}/decision", {"decision": decision, "allow_forward": False})

        def source_view(job_id):
            return next((job for job in a.state()["jobs"] if job["job_id"] == job_id), {})

        job_id = submit("b", "c", "d")["job_id"]
        decide(c, "ACCEPT")
        decide(d, "DECLINE")
        states = {ids["b"]: "PENDING", ids["c"]: "ACCEPTED", ids["d"]: "DECLINED"}

        def open_job_with_three_states():
            view = source_view(job_id)
            observed = {target["device_id"]: target["state"] for target in view.get("targets", ())}
            return view if observed == states else None

        view = wait(open_job_with_three_states)
        self.assertEqual((view["state"], view["progress"]["outcome"]), ("OPEN", "open"))
        outcomes = {target["state"]: target["progress"]["outcome"] for target in view["targets"]}
        self.assertEqual(outcomes, {"PENDING": "open", "ACCEPTED": "open", "DECLINED": "closed"})
        if page:
            job = page.locator(f'[data-id="{job_id}"]')
            partial_status = job.locator(".rt-transfer-status").filter(has_text="Hoàn tất một phần")
            for name, label in (("b", "Chờ đồng ý"), ("c", "Đã đồng ý"), ("d", "Từ chối")):
                card = job.locator(f'[data-device="{ids[name]}"] .job-target-name')
                expect(card).to_have_text(f"{name.upper()} · {label}")
            expect(partial_status).to_have_count(0)

        self.routes[ids["a"], ids["c"]] = LINK
        wait(lambda: any(target["device_id"] == ids["c"] and target["state"] == "VERIFIED"
                         for target in source_view(job_id).get("targets", ())))
        decide(b, "DECLINE")
        wait(lambda: source_view(job_id).get("progress", {}).get("outcome") == "partial")
        if page:
            expect(partial_status).to_have_count(1)
            expect(job.locator(".job-progress .rt-transfer-status")).to_have_text("Hoàn tất một phần")
            expect(job.get_by_text("1 / 3 đích xác minh", exact=True)).to_be_visible()

        no_delivery_job = submit("d")["job_id"]
        decide(d, "DECLINE")
        wait(lambda: source_view(no_delivery_job).get("progress", {}).get("outcome") == "no_delivery")
        if page:
            failed = page.locator(f'[data-id="{no_delivery_job}"]')
            expect(failed.locator(".job-progress .rt-transfer-status")).to_have_text("Không có đích nào hoàn tất")
            expect(failed.get_by_text("Hoàn tất một phần", exact=True)).to_have_count(0)


class _StubAgent:
    budgets = {}

    def __init__(self):
        self.calls = []

    async def start(self):
        pass

    async def stop(self):
        pass

    async def snapshot(self):
        return {"device": {"enrolled": False}}

    async def enroll(self, code, name):
        self.calls.append(("enroll", code, name))
        return {"device_id": "stub", "display_name": name}


class LocalApiGuardTests(unittest.TestCase):
    def setUp(self):
        self.agent = _StubAgent()
        server = NodeServer(lambda: self.agent)
        self.addCleanup(server.close)
        self.browser = Browser(server.port)

    def test_state_is_readable_and_actions_need_origin_session_and_csrf(self):
        status, body, response = self.browser.request("GET", "/api/state")
        self.assertEqual((status, body), (200, {"device": {"enrolled": False}}))
        self.assertIn("script-src 'self'", response.getheader("content-security-policy"))
        body = {"enrollment_code": "a" * 64, "display_name": "Node"}
        self.assertEqual(self.browser.request("POST", "/api/enroll", body)[0], 403)
        self.browser.open()
        self.assertEqual(self.browser.request("POST", "/api/enroll", body, origin=False)[0], 403)
        self.assertEqual(self.browser.request("POST", "/api/enroll", body, csrf=False)[0], 403)
        self.assertEqual(self.browser.request("POST", "/api/enroll", body, cookie=False)[0], 403)
        forged = Browser(self.browser.port).open()
        forged.cookie = self.browser.cookie
        self.assertEqual(forged.request("POST", "/api/enroll", body)[0], 403)
        self.assertEqual(self.agent.calls, [])
        self.assertEqual(self.browser.request("POST", "/api/enroll", body)[0], 200)
        self.assertEqual(self.agent.calls, [("enroll", "a" * 64, "Node")])
        self.assertEqual(self.browser.request("POST", "/api/enroll", {"enrollment_code": 1})[0], 400)

    def test_ui_assets_are_served_from_the_same_origin(self):
        for path, media in (("/app.js", "text/javascript"), ("/transfer-ui.js", "text/javascript"),
                            ("/transfer-ui.css", "text/css"), ("/style.css", "text/css"),
                            ("/theme.css", "text/css"), ("/elements.css", "text/css"),
                            ("/ratatoss-logo.webp", "image/webp"), ("/ratatoss-favicon.png", "image/png"),
                            ("/", "text/html")):
            with self.subTest(path=path):
                status, _, response = self.browser.request("GET", path)
                self.assertEqual(status, 200)
                self.assertTrue(response.getheader("content-type").startswith(media))


class RelayDialogTests(unittest.TestCase):
    def test_modal_keeps_keyboard_focus_through_a_poll(self):
        try:
            from playwright.sync_api import expect, sync_playwright
        except ImportError:
            self.skipTest("Install Playwright and Chromium to run the browser regression")

        offer_id = str(uuid4())
        progress = {"outcome": "open", "activity": [], "verified_bytes": 0, "total_bytes": 1}

        class Agent(_StubAgent):
            refreshed = False

            async def snapshot(self):
                target = {
                    "job_id": "target", "role": "TARGET", "offer_id": offer_id, "state": "OPEN",
                    "file_name": "incoming.bin", "progress": progress,
                    "relay_proposal": {"relay_profile": RELAY, "reason": "NO_DIRECT_ROUTE",
                                       "confirmed": bool(self.calls)},
                }
                source = {"job_id": "source", "role": "SOURCE", "state": "OPEN",
                          "file_name": "outgoing.bin", "progress": progress}
                return {
                    "device": {"enrolled": True, "controller": "online", "links": [RELAY],
                               "rx_slots": 1, "tx_slots": 1, "rx_active": 0, "tx_active": 0},
                    "offers": [], "pairs": [],
                    "jobs": [source, target] if self.refreshed else [target, source],
                }

            async def confirm_relay(self, offer, profile):
                self.calls.append((offer, profile))
                return {"state": "CONFIRMED"}

        agent = Agent()
        server = NodeServer(lambda: agent)
        self.addCleanup(server.close)
        with sync_playwright() as playwright:
            with playwright.chromium.launch(executable_path=os.environ.get("RATATOSS_TEST_CHROMIUM")) as browser:
                page = browser.new_page()
                page.goto(f"http://127.0.0.1:{server.port}/")
                expect(page.get_by_role("heading", name="Tổng quan", exact=True)).to_be_visible()
                expect(page.locator("#luot-truyen-dang-mo")).to_have_text("2")
                # Progress is the second tab of the "Luồng truyền" sidebar entry.
                page.get_by_role("navigation", name="Điều hướng chính").get_by_role(
                    "link", name="Luồng truyền", exact=True).click()
                page.locator("#luong-truyen").get_by_role("link", name="Tiến độ", exact=True).click()
                page.get_by_role("button", name="Chuyển đường truyền").click()
                confirm = page.get_by_role("button", name="Xác nhận chuyển")
                expect(confirm).to_be_focused()

                agent.refreshed = True
                jobs = page.locator("#danh-sach-tien-do > .rt-transfer-item")
                expect(jobs.first).to_have_attribute("data-id", "source")
                expect(page.locator("dialog:modal")).to_be_visible()
                expect(confirm).to_be_focused()

                with page.expect_response(lambda response: response.url.endswith(f"/api/offers/{offer_id}/relay")) as sent:
                    page.keyboard.press("Enter")
                self.assertTrue(sent.value.ok)
                self.assertEqual(agent.calls, [(offer_id, RELAY)])


class ControllerContractTests(Lab):
    def test_source_may_propose_the_job_id_and_heartbeat_reports_new_epochs(self):
        a, b = self.client(), self.client()
        devices = []
        for client in (a, b):
            enrolled = client.request("POST", "/v1/devices/enroll", auth=False, body={
                "enrollment_code": self.enrollment_code(), "display_name": "Node"}).body
            client.token = enrolled["device_token"]
            devices.append(enrolled["device_id"])
        opened = a.post("/v1/pairs", key=str(uuid4()))
        b.post("/v1/pairs/claim", {"pair_code": opened["pair_code"]}, key=str(uuid4()))
        for client in (a, b):
            client.post(f"/v1/pairs/{opened['pair_id']}/decision", {"decision": "CONFIRM"}, key=str(uuid4()))
        boot = str(uuid4())
        beat = {"boot_id": boot, "free_rx_slots": 1, "free_tx_slots": 1, "active_assignment_ids": []}
        self.assertTrue(a.post("/v1/devices/me/heartbeat", beat)["reconcile_required"])
        self.assertFalse(a.post("/v1/devices/me/heartbeat", beat)["reconcile_required"])

        payload = hashlib.sha256(b"x").hexdigest()
        manifest = {"version": 1, "name": "x.bin", "size": 1, "piece_size": 1, "batch_size": 1,
                    "sha256": payload, "pieces": [{"index": 0, "offset": 0, "size": 1, "sha256": payload}],
                    "batches": [{"index": 0, "offset": 0, "size": 1, "sha256": payload}]}
        job_id = str(uuid4())
        body = {"job_id": job_id, "manifest": manifest, "target_device_ids": [devices[1]]}
        key = str(uuid4())
        self.assertEqual(a.post("/v1/jobs", body, key=key)["job_id"], job_id)
        self.assertEqual(a.post("/v1/jobs", body, key=key)["job_id"], job_id)
        with self.assertRaises(ControllerError) as conflict:
            a.post("/v1/jobs", body, key=str(uuid4()))
        self.assertEqual(conflict.exception.status, 409)
        for invalid_id in ("not-a-uuid", None):
            with self.subTest(job_id=invalid_id):
                with self.assertRaises(ControllerError) as invalid:
                    a.post("/v1/jobs", dict(body, job_id=invalid_id), key=str(uuid4()))
                self.assertEqual(invalid.exception.status, 400)


class _NoDirectPath:
    async def send(self, *_args, **_kwargs):
        raise CrocError("DIRECT_PATH_UNAVAILABLE")

    async def receive(self, *_args, **_kwargs):
        raise CrocError("DIRECT_PATH_UNAVAILABLE")


class RelayConfirmationTests(EnrolledLab):
    """ADR 0003: relay payload only after the affected target's own confirmation."""

    def offer_ready(self, agent):
        return any(offer["state"] == "PENDING" for offer in agent.offers)

    def status(self, agent, job_id):
        return agent.client.get(f"/v1/jobs/{job_id}/status")

    def test_legacy_relay_config_starts_node_and_waits_for_the_targets_confirmation(self):
        data = self.root / "b"
        data.mkdir()
        downloads = self.root / "downloads-b"
        downloads.mkdir()
        config = data / "node.toml"
        legacy = (
            '[controller]\nurl = "https://controller.lab:9443"\n'
            f"[transfer]\ndownload_dir = {json.dumps(str(downloads))}\n"
            f'[links.{RELAY}]\nrelay = "127.0.0.1:9009"\npassword_file = "relay.pass"\n'
            'min_goodput_bps = 8000000\nsetup_ms = 2200\nverify_commit_ms = 400\nmargin_ms = 500\n'
            'adapter_timeout_ms = 180000\n'
        )
        config.write_text(legacy, encoding="utf-8")
        (data / "relay.pass").write_text("synthetic-test-password", encoding="utf-8")
        adapter = self.enterContext(patch("ratatoss.transport.CrocAdapter", return_value=self.croc.node("b")))
        with (
            patch("ratatoss.app.create_app", wraps=create_app) as create,
            patch("ratatoss.controller_client.ControllerClient", return_value=self.client()),
        ):
            prepare_node(NodeSettings(8765, data), 8765, config, bundled_croc=self.root / "croc.exe")
            b = create.call_args.args[1]
        self.addCleanup(b.store.close)
        self.assertEqual(b.relay_links, {RELAY})

        async def scenario():
            a, = await self.enrolled("a")
            await b.enroll(self.enrollment_code(), "B")
            self.connect(a, b)
            self.routes[a.credentials.device_id, b.credentials.device_id] = RELAY
            self.runtime.config = self.config(relay_links={RELAY})
            path = self.source_file(2 * BATCH)
            job_id = (await a.create_job(path, [b.credentials.device_id]))["job_id"]
            await drive([a, b], lambda: self.offer_ready(b))
            offer_id = b.offers[0]["offer_id"]
            await b.decide_offer(offer_id, "ACCEPT", False)
            await drive([a, b], lambda: (self.status(b, job_id)["target"].get("relay_proposal") or {})
                        .get("reason") == "NO_DIRECT_ROUTE")
            await drive([a, b], lambda: any(job.get("relay_proposal") for job in
                                            [b._job_view(j) for j in b.store.list_jobs()]))
            self.assertIsNone(self.row("SELECT 1 FROM assignments"))
            self.assertEqual(self.status(b, job_id)["target"]["relay_proposal"],
                             {"relay_profile": RELAY, "reason": "NO_DIRECT_ROUTE", "confirmed": False})
            self.assertEqual(self.status(a, job_id)["targets"][0]["relay"], "WAITING_CONFIRMATION")

            # A stale RX assignment must also be stopped by the upgraded Node.
            await drive([a, b], lambda: job_id in b.reconciled)
            assignment = {
                "assignment_id": str(uuid4()), "role": "RX", "state": "OFFERED", "job_id": job_id,
                "batch_id": 0, "relay_profile": RELAY, "manifest_sha256": b.store.local_job(
                    job_id)["manifest"].manifest_sha256(),
            }
            with patch.object(b, "_report_failure") as report:
                await b._accept_assignment(assignment, time.monotonic())
            report.assert_awaited_once_with(assignment["assignment_id"], "NO_SLOT")
            adapter.assert_not_called()

            # Only the target may confirm, and only a profile actually offered to it.
            with self.assertRaises(ControllerError) as other:
                a.client.post(f"/v1/offers/{offer_id}/relay-consent", {"relay_profile": RELAY}, key=str(uuid4()))
            self.assertEqual(other.exception.status, 404)
            with self.assertRaises(ControllerError) as unknown:
                b.client.post(f"/v1/offers/{offer_id}/relay-consent", {"relay_profile": LINK}, key=str(uuid4()))
            self.assertEqual(unknown.exception.status, 409)
            with self.assertRaises(Exception) as stale:
                await b.confirm_relay(offer_id, "old-relay")
            self.assertEqual(stale.exception.code, "STALE_RELAY_PROPOSAL")
            self.assertIsNone(self.row("SELECT 1 FROM relay_consents"))

            confirmed = await b.confirm_relay(offer_id, RELAY)
            again = b.client.post(f"/v1/offers/{offer_id}/relay-consent", {"relay_profile": RELAY},
                                  key=str(uuid4()))
            self.assertEqual(again["confirmed_at"], confirmed["confirmed_at"])
            await drive([a, b], lambda: b.store.local_job(job_id)["delivery_state"] == "PUBLISHED")
            delivered = Path(b.store.local_job(job_id)["delivery_path"])
            self.assertEqual(delivered.read_bytes(), path.read_bytes())
            consent_ms = self.row("SELECT confirmed_at_ms FROM relay_consents")[0]
            self.assertEqual(self.row("SELECT count(*) FROM assignments WHERE created_at_ms < ?",
                                      (consent_ms,))[0], 0)

        asyncio.run(scenario())
        adapter.assert_called_once()
        profile = adapter.call_args.args[2]
        self.assertEqual((profile.endpoint, profile.transport, profile.direct_only),
                         ("127.0.0.1:9009", "relay", False))
        self.assertEqual(config.read_text(encoding="utf-8"), legacy)

    def test_one_direct_path_failure_offers_relay_only_to_the_affected_target(self):
        async def scenario():
            factories = {
                "b": lambda link: _NoDirectPath() if link == LINK else self.croc.node("b"),
            }
            a, b, c = await self.enrolled("a", "b", "c", b={"adapters": factories["b"]})
            self.connect(a, b)
            self.connect(a, c)
            ids = {name: agent.credentials.device_id for name, agent in zip("abc", (a, b, c))}
            self.routes[ids["a"], ids["b"]] = LINK
            self.routes[ids["a"], ids["c"]] = LINK
            self.runtime.config = self.config(relay_routes={(ids["a"], ids["b"]): RELAY})
            path = self.source_file(BATCH + 5)
            job_id = (await a.create_job(path, [ids["b"], ids["c"]]))["job_id"]
            for agent in (b, c):
                await drive([a, b, c], lambda: self.offer_ready(agent))
                await agent.decide_offer(agent.offers[0]["offer_id"], "ACCEPT", False)
            await drive([a, b, c], lambda: (self.status(b, job_id)["target"].get("relay_proposal") or {})
                        .get("reason") == "DIRECT_PATH_UNAVAILABLE")
            await drive([a, b, c], lambda: c.store.local_job(job_id)["delivery_state"] == "PUBLISHED")
            self.assertIsNone(self.status(c, job_id)["target"]["relay_proposal"])
            self.assertEqual(self.row("SELECT count(*) FROM assignments WHERE target_device_id = ? "
                                      "AND state = 'FAILED'", (ids["b"],))[0], 1)
            self.assertIsNone(self.row("SELECT 1 FROM assignments WHERE relay_profile = ?", (RELAY,)))
            self.assertEqual(self.croc.spawns["b", "RX"], 0)

            await drive([a, b, c], lambda: b.statuses.get(job_id, {}).get("target", {}).get("relay_proposal"))
            await b.confirm_relay(b.store.local_job(job_id)["offer_id"], RELAY)
            await drive([a, b, c], lambda: b.store.local_job(job_id)["delivery_state"] == "PUBLISHED")
            self.assertEqual(Path(b.store.local_job(job_id)["delivery_path"]).read_bytes(), path.read_bytes())
            self.assertIsNotNone(self.row("SELECT 1 FROM assignments WHERE target_device_id = ? "
                                          "AND relay_profile = ? AND state = 'ACKED'", (ids["b"], RELAY)))

        asyncio.run(scenario())

    def test_controller_schema_one_gains_relay_consents_and_route_measurements(self):
        path = self.root / "old-controller.sqlite3"
        with closing(open_database(path, "controller")) as db:
            db.execute("DROP TABLE advance_relay_consents")
            db.execute("DROP INDEX relay_invitations_one_open")
            db.execute("DROP TABLE relay_invitations")
            db.execute("DROP INDEX assignments_session")
            db.execute("ALTER TABLE assignments DROP COLUMN session_id")
            db.execute("DROP TABLE route_setup_measurements")
            db.execute("DROP TABLE route_measurements")
            db.execute("DROP TABLE relay_consents")
            db.execute("PRAGMA user_version = 1")
            db.commit()
        with closing(open_database(path, "controller")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (7,))
            self.assertEqual(db.execute(
                "SELECT name FROM sqlite_schema WHERE name IN ('relay_consents', 'relay_invitations', "
                "'route_measurements', 'route_setup_measurements') ORDER BY name"
            ).fetchall(), [("relay_consents",), ("relay_invitations",), ("route_measurements",),
                           ("route_setup_measurements",)])


class HelperTests(unittest.TestCase):
    def test_file_names_are_safe_and_never_replace_existing_files(self):
        self.assertEqual(safe_file_name('a<b>:c?.txt'), "a_b__c_.txt")
        self.assertEqual(safe_file_name("CON.txt"), "_CON.txt")
        self.assertEqual(safe_file_name("tail. "), "tail")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "x.bin").write_bytes(b"")
            self.assertEqual(free_destination(root, "x.bin").name, "x (1).bin")

    def test_one_node_selects_a_separate_croc_for_each_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            regular, patched = root / "croc.exe", root / "croc-direct.exe"
            path = root / "node.toml"
            budget = ('endpoint = "localhost:9009"\ntransport = "derp"\nmin_goodput_bps = 8000000\n'
                      'setup_ms = 20\nverify_commit_ms = 2\nmargin_ms = 5\nadapter_timeout_ms = 1000\n')
            links = f"[links.relay]\n{budget}[links.direct]\n{budget}direct_only = true\n"
            header = '[controller]\nurl = "https://controller.lab"\n[croc]\n'
            path.write_text(header + links, encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "separate croc.direct_only_executable"):
                NodeConfig.load(path, bundled_croc=regular)
            path.write_text(header + f"direct_only_executable = '{patched}'\n" + links, encoding="utf-8")
            config = NodeConfig.load(path, bundled_croc=regular)
            with patch("ratatoss.transport.CrocAdapter") as build:
                adapter = config.croc_adapters(root / "work")
                adapter("direct")
                adapter("relay")
                adapter("direct")
                calls = [(call.args[0], call.args[2].direct_only) for call in build.call_args_list]
                self.assertEqual(calls, [(patched, True), (regular, False)])

            # The installer ships croc-direct.exe beside croc.exe (#9), so the
            # same mixed config needs no path when both bundled files are known.
            path.write_text(header + links, encoding="utf-8")
            bundled = NodeConfig.load(path, bundled_croc=regular, bundled_direct_croc=patched)
            self.assertEqual((bundled.croc_executable, bundled.direct_only_executable), (regular, patched))
            with patch("ratatoss.transport.CrocAdapter") as build:
                adapter = bundled.croc_adapters(root / "work")
                adapter("direct")
                adapter("relay")
                calls = [(call.args[0], call.args[2].direct_only) for call in build.call_args_list]
                self.assertEqual(calls, [(patched, True), (regular, False)])
            # A path named in the config still wins over the bundled file.
            own = root / "own" / "croc-direct.exe"
            path.write_text(header + f"direct_only_executable = '{own}'\n" + links, encoding="utf-8")
            self.assertEqual(NodeConfig.load(path, bundled_croc=regular,
                                             bundled_direct_croc=patched).direct_only_executable, own)
            # A Node with only direct links runs without upstream Croc.
            path.write_text(header + f"[links.direct]\n{budget}direct_only = true\n", encoding="utf-8")
            direct_only = NodeConfig.load(path, bundled_croc=regular, bundled_direct_croc=patched)
            self.assertEqual((direct_only.croc_executable, direct_only.direct_only_executable), (None, patched))
            self.assertEqual(direct_only.relay_links(), frozenset())
            # An older direct-only config names the patched Croc in
            # croc.executable. That declared path still wins over the bundle.
            legacy = root / "legacy" / "croc-direct.exe"
            path.write_text(header + f"executable = '{legacy}'\n[links.direct]\n{budget}direct_only = true\n",
                            encoding="utf-8")
            kept = NodeConfig.load(path, bundled_croc=regular, bundled_direct_croc=patched)
            self.assertEqual((kept.croc_executable, kept.direct_only_executable), (legacy, None))
            with patch("ratatoss.transport.CrocAdapter") as build:
                kept.croc_adapters(root / "work")("direct")
                self.assertEqual([(call.args[0], call.args[2].direct_only) for call in build.call_args_list],
                                 [(legacy, True)])
            # With a relay link too, croc.executable serves relay and the
            # bundled direct-only Croc serves the direct link.
            path.write_text(header + f"executable = '{legacy}'\n" + links, encoding="utf-8")
            mixed = NodeConfig.load(path, bundled_croc=regular, bundled_direct_croc=patched)
            self.assertEqual((mixed.croc_executable, mixed.direct_only_executable), (legacy, patched))

    def test_node_config_rejects_insecure_controllers_and_resolves_relative_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = root / "node.toml"
            config.write_text('[controller]\nurl = "http://controller.lab:9443"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                NodeConfig.load(config)
            config.write_text('[controller]\nurl = "https://user:pw@controller.lab"\n', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "credentials"):
                NodeConfig.load(config)
            config.write_text(
                '[controller]\nurl = "https://controller.lab:9443"\nca_file = "ca.pem"\n'
                '[transfer]\nrx_slots = 1\ntx_slots = 0\n'
                '[croc]\nexecutable = "' + str(root / "croc.exe").replace("\\", "\\\\") + '"\n'
                '[links.lab-lan]\nendpoint = "192.168.1.10:9009"\npassword_file = "relay.pass"\n'
                'min_goodput_bps = 8000000\nsetup_ms = 2200\nverify_commit_ms = 400\nmargin_ms = 500\n'
                'adapter_timeout_ms = 180000\n', encoding="utf-8")
            bundled = root / "packaged" / "croc.exe"
            loaded = NodeConfig.load(config, bundled_croc=bundled)
            self.assertEqual(loaded.croc_executable, root / "croc.exe")
            self.assertEqual(loaded.ca_file, root / "ca.pem")
            self.assertEqual((loaded.rx_slots, loaded.tx_slots), (1, 0))
            self.assertEqual(loaded.links["lab-lan"].password_file, root / "relay.pass")
            self.assertNotIn("relay.pass", repr(loaded.links["lab-lan"]))
            self.assertEqual(set(loaded.budgets()), {"lab-lan"})
            # Every link relays unless it runs the direct-only profile of #89.
            self.assertEqual(loaded.relay_links(), {"lab-lan"})
            direct = config.read_text(encoding="utf-8").replace(
                'password_file = "relay.pass"\n', 'transport = "derp"\ndirect_only = true\n')
            config.write_text(direct, encoding="utf-8")
            self.assertEqual(NodeConfig.load(config).relay_links(), frozenset())
            config.write_text(direct.replace('transport = "derp"\n', ""), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "direct_only needs transport derp"):
                NodeConfig.load(config)
            config.write_text(direct.replace("direct_only = true\n", ""), encoding="utf-8")
            self.assertIsNone(NodeConfig.load(config).links["lab-lan"].password_file)
            config.write_text(direct.replace('transport = "derp"\ndirect_only = true\n', ""), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "password_file is required"):
                NodeConfig.load(config)
            config.write_text(direct, encoding="utf-8")
            without_executable = [line for line in config.read_text(encoding="utf-8").splitlines()
                                  if line != "[croc]" and not line.startswith("executable = ")]
            config.write_text("\n".join(without_executable), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "require croc.executable"):
                NodeConfig.load(config)
            self.assertEqual(NodeConfig.load(config, bundled_croc=bundled).croc_executable, bundled)


if __name__ == "__main__":
    unittest.main()
