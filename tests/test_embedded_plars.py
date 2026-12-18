"""Exercise embedded PLARS through the paired Node and loopback HTTP."""

import asyncio
import json
from uuid import uuid4

from ratatoss.controller.config import load_embedded_plars
from ratatoss.controller.runtime import wall_clock_ms
from ratatoss.controller_client import ControllerClient, ControllerError
from ratatoss.embedded_controller import EmbeddedRuntime, profiles_for
from ratatoss.job_roster import CredentialPackage
from ratatoss.manifest import build_manifest
from ratatoss.paired_node import PairedNode
from ratatoss.store import NodeStore
from test_controller_pairing import ControllerServer
from test_node_agent import BUDGET, FakeCroc
from test_pairing import Fixture, wait_for


PROFILE = """
max_sessions = 4

[plars]
alpha = 0.25
tolerance_ms = 0
starvation_ms = 1000
cooldown_ms = 10000
min_gain_ms = 2000
min_gain_permille = 100
decision_log = "plars.jsonl"
mode = "swarm"

[plars.bottlenecks]
uplink = 8000000
local-ap = 20000000

[links.direct]
max_sessions = 4
origin_resources = ["uplink"]
origin_wan = true
peer_resources = ["local-ap"]
peer_wan = false
"""

RELAY_PROFILE = """
[links.relay]
max_sessions = 1
origin_resources = ["uplink"]
origin_wan = true
peer_resources = ["local-ap"]
peer_wan = true
"""


class EmbeddedPlarsTests(Fixture):
    def write_profile(self, contents):
        (self.a.data_dir / "embedded-plars.toml").write_text(contents, encoding="utf-8")

    def trace(self):
        path = self.a.data_dir / "plars.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def pair_managers(self, target):
        code = self.a.open("Source")["session"]["code"]
        target.join(code, "Target")
        self.until(self.a, "CONFIRM")
        self.until(target, "CONFIRM")
        self.decide(target, "CONFIRM")
        self.decide(self.a, "CONFIRM")
        wait_for(lambda: target.state()["pairs"])

    def paired_node(self, manager, name, croc):
        download = manager.data_dir / "downloads"
        download.mkdir(exist_ok=True)
        return PairedNode(NodeStore(manager.data_dir), manager, {"direct": BUDGET},
                          lambda _profile: croc.node(name), download_dir=download, poll_s=0.05)

    def test_explicit_profile_dispatches_real_leases(self):
        self.pair_managers(self.b)
        self.write_profile(PROFILE)
        croc = FakeCroc()
        source = self.paired_node(self.a, "A", croc)
        target = self.paired_node(self.b, "B", croc)
        fixture = self.root / "fixture.bin"
        payload = b"synthetic PLARS fixture"
        fixture.write_bytes(payload)

        async def until(read):
            async with asyncio.timeout(18):
                while not (result := await read()):
                    await asyncio.sleep(0.05)
                return result

        async def transfer():
            await source.start()
            await target.start()
            try:
                result = await source.create_job(fixture, [target.pairing.identity.device_id])
                job_id = result["job_id"]

                async def pending():
                    return next((item for item in (await target.snapshot())["offers"]
                                 if item["state"] == "PENDING"), None)

                offer = await until(pending)
                self.assertEqual(croc.spawns["A", "TX"], 0)
                await target.decide_offer(offer["offer_id"], "ACCEPT", True)

                async def complete():
                    status = source.source.statuses.get(job_id, {})
                    return status if status.get("state") == "COMPLETE" else None

                status = await until(complete)
                self.assertEqual((target.download_dir / fixture.name).read_bytes(), payload)
                self.assertEqual(status.get("scheduler"), "PLARS")
                return job_id
            finally:
                await asyncio.gather(source.stop(), target.stop())

        job_id = asyncio.run(transfer())
        decisions = [record for record in self.trace() if record["job_id"] == job_id and record["selections"]]
        record, = decisions
        grant, = record["selections"]
        self.assertEqual(record["inputs"]["bottlenecks_bps"]["uplink"], 8_000_000)
        self.assertEqual(grant["source_id"], self.a.identity.device_id)
        self.assertEqual(grant["target_id"], self.b.identity.device_id)
        self.assertEqual(grant["goodput_bps"], 8_000_000)

    def test_absent_profile_enables_default_plars_over_http(self):
        self.pair_managers(self.b)
        runtime, source = self.loopback()
        self.assertTrue(runtime.config.plars.adaptive_sessions)
        job, _ = self.make_job(source, [self.b])
        response = source.request("GET", f"/v1/jobs/{job['job_id']}/status")
        self.assertEqual(response.body["scheduler"], "PLARS")

    def loopback(self, *, relay=False, clock=None):
        profiles = profiles_for({"direct": BUDGET, **({"relay": BUDGET} if relay else {})})
        runtime = EmbeddedRuntime(self.a.data_dir, self.a, lambda: "Source", profiles)
        if clock is not None:
            runtime.clock = clock
        server = ControllerServer(runtime.database, runtime.clock, app=runtime.app())
        self.addCleanup(server.close)
        return runtime, ControllerClient(f"http://127.0.0.1:{server.port}", allow_http=True,
                                         token=runtime.local_bearer)

    def make_job(self, source, targets):
        file = self.root / "scheduler.bin"
        file.write_bytes(b"ab")
        manifest = build_manifest(file, piece_size=1, batch_size=1)
        job = source.post("/v1/jobs", key=str(uuid4()), body={
            "manifest": json.loads(manifest.to_json()),
            "target_device_ids": [manager.identity.device_id for manager in targets],
        })
        return job, manifest

    def accept(self, source, job, target, *, forward):
        offer = next(offer for offer in job["offers"] if offer["target_device_id"] == target.identity.device_id)
        pair = source.with_token(target.credentials.bearer(self.a.identity.device_id))
        pair.post(f"/v1/offers/{offer['offer_id']}/decision", key=str(uuid4()), body={
            "decision": "ACCEPT", "manifest_sha256": job["manifest_sha256"], "allow_forward": forward,
        })
        package = CredentialPackage.parse(pair.post(f"/v1/jobs/{job['job_id']}/credentials"))
        client = source.with_token(package.token)
        client.post(f"/v1/jobs/{job['job_id']}/roster")
        return client, offer["offer_id"]

    def touch(self, client, job, verified, *, rx=1, tx=1, scoped=True):
        scope = {"job_scope": job} if scoped else {}
        boot = str(uuid4())
        client.request("POST", "/v1/devices/me/heartbeat", body={
            "boot_id": boot, "free_rx_slots": rx, "free_tx_slots": tx, "active_assignment_ids": [],
        }, **scope)
        client.request("POST", f"/v1/jobs/{job}/reconcile", key=str(uuid4()), body={
            "boot_id": boot, "verified_batch_ids": verified,
        }, **scope)

    @staticmethod
    def assignments(client, job):
        return client.request("GET", "/v1/devices/me/assignments", job_scope=job).body["assignments"]

    def test_shared_uplink_seeds_and_forwards_only_after_verified_ack(self):
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        third = self.node("C", 13)
        self.pair_managers(third)
        _, source = self.loopback()
        job, manifest = self.make_job(source, [self.b, third])
        job_id = job["job_id"]
        first, _ = self.accept(source, job, self.b, forward=True)
        self.touch(source, job_id, [0, 1], rx=0, tx=2, scoped=False)
        self.touch(first, job_id, [])
        seed, = wait_for(lambda: self.assignments(first, job_id))
        self.assertEqual(seed["batch_id"], 0)
        ready = first.request("POST", f"/v1/assignments/{seed['assignment_id']}/ready",
                              key=str(uuid4()), job_scope=job_id).body
        self.assertEqual(ready["state"], "RUNNING")

        second, _ = self.accept(source, job, third, forward=False)
        # Synthetic snapshot: C has independently verified batch 1 and needs batch 0.
        self.touch(second, job_id, [1])

        def stalled_by_uplink():
            return any(record["job_id"] == job_id
                       and record["inputs"]["held_assignments"]
                       and any(resource["resource_id"] == "uplink" and resource["available_bps"] == 0
                               for resource in record["inputs"]["resources"])
                       and any(device["device_id"] == third.identity.device_id
                               for device in record["inputs"]["devices"])
                       for record in self.trace())

        wait_for(stalled_by_uplink)
        self.assertEqual(self.assignments(second, job_id), [])
        outcome = first.request("POST", f"/v1/assignments/{seed['assignment_id']}/ack",
                                key=str(uuid4()), job_scope=job_id,
                                body={"batch_sha256": manifest.batches[0].sha256}).body
        self.assertEqual(outcome["outcome"], "ACKED")
        forward, = wait_for(lambda: self.assignments(second, job_id))
        self.assertEqual((forward["source_device_id"], forward["batch_id"], forward["relay_profile"]),
                         (self.b.identity.device_id, 0, "direct"))
        self.assertFalse(ready["croc_code"] in json.dumps(self.trace()), "decision log contained a session code")

    def test_shorter_eta_wins_shared_capacity_then_slow_target_gets_turn(self):
        self.write_profile(PROFILE)
        self.pair_managers(self.b)
        third = self.node("C", 13)
        self.pair_managers(third)
        now = wall_clock_ms()
        _, source = self.loopback(clock=lambda: now)
        job, _ = self.make_job(source, [self.b, third])
        job_id = job["job_id"]
        fast, _ = self.accept(source, job, self.b, forward=False)
        slow, _ = self.accept(source, job, third, forward=False)
        self.touch(fast, job_id, [1])
        self.touch(slow, job_id, [])

        now += 500
        self.touch(source, job_id, [0, 1], rx=0, tx=2, scoped=False)
        first, = wait_for(lambda: self.assignments(fast, job_id))
        self.assertEqual(self.assignments(slow, job_id), [])
        first_decision = next(record for record in self.trace() if record["selections"])
        eta = {item["device_id"]: item["eta_ms"] for item in first_decision["inputs"]["devices"]}
        self.assertLess(eta[self.b.identity.device_id], eta[third.identity.device_id])

        now += 600
        fast.request("POST", f"/v1/assignments/{first['assignment_id']}/fail", key=str(uuid4()),
                     body={"code": "NO_SLOT"}, job_scope=job_id)
        promoted, = wait_for(lambda: self.assignments(slow, job_id))
        self.assertEqual(promoted["source_device_id"], self.a.identity.device_id)
        self.assertEqual(self.assignments(fast, job_id), [])

    def test_relay_remains_blocked_until_this_target_confirms(self):
        self.write_profile(PROFILE + RELAY_PROFILE)
        self.pair_managers(self.b)
        _, source = self.loopback(relay=True)
        job, manifest = self.make_job(source, [self.b])
        job_id = job["job_id"]
        target, offer = self.accept(source, job, self.b, forward=False)
        self.touch(source, job_id, [0, 1], scoped=False)
        self.touch(target, job_id, [1])
        direct, = wait_for(lambda: self.assignments(target, job_id))
        self.assertEqual(direct["relay_profile"], "direct")
        target.request("POST", f"/v1/assignments/{direct['assignment_id']}/fail", key=str(uuid4()),
                       body={"code": "DIRECT_PATH_UNAVAILABLE"}, job_scope=job_id)
        self.assertEqual(self.assignments(target, job_id), [])
        with self.assertRaises(ControllerError) as denied:
            source.request("POST", f"/v1/offers/{offer}/relay-consent", key=str(uuid4()),
                           body={"relay_profile": "relay"})
        self.assertEqual(denied.exception.status, 404)
        target.request("POST", f"/v1/offers/{offer}/relay-consent", key=str(uuid4()),
                       body={"relay_profile": "relay"}, job_scope=job_id)
        relay, = wait_for(lambda: self.assignments(target, job_id))
        self.assertEqual(relay["relay_profile"], "relay")
        self.assertEqual(relay["batch_id"], direct["batch_id"])
        self.assertNotEqual(relay["assignment_id"], direct["assignment_id"])
        path = f"/v1/assignments/{relay['assignment_id']}"
        ready = target.request("POST", f"{path}/ready", key=str(uuid4()), job_scope=job_id).body
        self.assertIs(ready["accepts_measurement"], True)
        ack = {"batch_sha256": manifest.batches[relay["batch_id"]].sha256,
               "measurement": {"kind": "relay", "elapsed_ns": 2_000_000,
                               "measured_at": "2026-12-17T07:00:00.000Z"}}
        invalid = dict(ack, measurement=dict(ack["measurement"], elapsed_ns=True))
        with self.assertRaises(ControllerError) as bad_sample:
            target.request("POST", f"{path}/ack", key=str(uuid4()), body=invalid, job_scope=job_id)
        self.assertEqual(bad_sample.exception.status, 400)
        ack_key = str(uuid4())
        for _ in range(2):
            outcome = target.request("POST", f"{path}/ack", key=ack_key, body=ack, job_scope=job_id).body
            self.assertEqual(outcome["outcome"], "ACKED")
        flow = source.request("GET", f"/v1/jobs/{job_id}/status").body["transfer_flow"]
        self.assertEqual(flow["links"], [{
            "from": self.a.identity.device_id, "to": self.b.identity.device_id,
            "kind": "relay", "goodput_bps": 4_000, "measured_at": "2026-12-17T07:00:00.000Z",
        }])

    def test_invalid_profile_is_rejected(self):
        profiles = profiles_for({"direct": BUDGET})
        for profile, error in (
                (PROFILE.replace('["uplink"]', '["typo"]'), "resource metadata"),
                (PROFILE.replace("max_sessions = 4", "max_sessions = 0", 1), "positive integer"),
                (PROFILE + RELAY_PROFILE, "configured Node transport profiles"),
        ):
            with self.subTest(error=error):
                self.write_profile(profile)
                # EmbeddedRuntime falls back to the fixed schedule; see test_embedded_plars_review.
                with self.assertRaisesRegex(ValueError, error):
                    load_embedded_plars(self.a.data_dir / "embedded-plars.toml", profiles,
                                        self.a.identity.device_id)
