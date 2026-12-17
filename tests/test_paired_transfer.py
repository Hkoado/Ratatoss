"""Paired transfer using real controller HTTP and SQLite, with synthetic transports."""

import asyncio
import hashlib
import json
import secrets
import sys
import time
from dataclasses import replace
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace
from uuid import uuid4

from ratatoss.controller.common import HEARTBEAT_TIMEOUT_MS
from ratatoss.controller_client import ControllerError, ControllerUnavailable
from ratatoss.job_roster import CredentialPackage, Member, Roster, secret_digest
from ratatoss.paired_node import CONTROLLER_IDLE_S, PairedNode, TargetClient
from ratatoss.store import NodeStore
from ratatoss.transport import _PayloadProgress
from test_node_agent import BUDGET, Browser, FakeCroc, NodeServer, wait
from test_pairing import Fixture, wait_for


class PairedTransferTests(Fixture):
    def paired_adapters(self):
        self.exchange()
        self.decide(self.b, "CONFIRM")
        self.decide(self.a, "CONFIRM")
        wait_for(lambda: self.b.state()["pairs"])
        return FakeCroc()

    def paired_node(self, manager, name, croc):
        download = manager.data_dir / "downloads"
        download.mkdir(exist_ok=True)
        return PairedNode(NodeStore(manager.data_dir), manager, {"direct": BUDGET},
                          lambda _profile: croc.node(name), download_dir=download, poll_s=0.1)

    def test_both_nodes_can_send_and_unpair_keeps_an_accepted_job(self):
        croc = self.paired_adapters()
        a, b = self.paired_node(self.a, "A", croc), self.paired_node(self.b, "B", croc)

        async def until(predicate):
            async with asyncio.timeout(20):
                while not (result := await predicate()):
                    await asyncio.sleep(0.1)
                return result

        async def offer(node):
            return next((offer for offer in (await node.snapshot())["offers"] if offer["state"] == "PENDING"), None)

        async def transfer(sender, receiver, name, kind, *, unpair=False):
            receive = receiver.adapters("direct").receive

            async def measured_receive(*args, **kwargs):
                await receive(*args, **kwargs)
                output = _PayloadProgress(observe_progress=False, observe_measurement=True)
                output.feed(f"Ratatoss RX measurement: kind={kind} elapsed_ns=2000000000".encode(), 1.0)
                return SimpleNamespace(route_sample=output.route_sample,
                                       stopped_at="2026-12-17T07:00:00.000Z")

            original_adapter = receiver.adapters
            receiver.adapters = lambda profile: SimpleNamespace(receive=measured_receive,
                                                                 send=original_adapter(profile).send)
            send_allowed = asyncio.Event()
            if unpair:
                original = sender.source.adapters("direct")

                class HeldSender:
                    async def send(self, *args, **kwargs):
                        await send_allowed.wait()
                        return await original.send(*args, **kwargs)

                adapter = HeldSender()
                sender.source.adapters = lambda _profile: adapter
            raw = name.encode() * 4096
            path = self.root / name
            path.write_bytes(raw)
            result = await sender.create_job(path, [receiver.pairing.identity.device_id])
            self.assertTrue(result["published"])
            job_id = result["job_id"]
            pending = await until(lambda: offer(receiver))
            await receiver.decide_offer(pending["offer_id"], "ACCEPT", False)
            if unpair:
                other_path = self.root / "pending.txt"
                other_path.write_bytes(raw)
                other = await sender.create_job(other_path, [receiver.pairing.identity.device_id])

                async def keys_ready():
                    agent = receiver.targets[job_id]
                    saved = agent.client.saved()
                    return (saved and saved["published"]
                            and receiver.pairing.identity.dial_public in sender.pairing._job_dial_keys)

                await until(keys_ready)
                peer = receiver.pair(sender.pairing.identity.device_id)
                package = CredentialPackage.parse(receiver.targets[job_id].client.saved()["private"])
                client = receiver.remote_client(peer, package.token)
                with self.assertRaises(ControllerError) as outside_job:
                    await asyncio.to_thread(client.request, "GET", f"/v1/jobs/{other['job_id']}/status",
                                            job_scope=job_id)
                self.assertEqual(outside_job.exception.status, 404)
                await asyncio.to_thread(sender.pairing.revoke, receiver.pairing.identity.device_id)

                async def revoked_offer():
                    state = sender.source.statuses.get(other["job_id"], {})
                    return any(item["state"] == "REVOKED" for item in state.get("targets", []))

                await until(revoked_offer)
                response = await asyncio.to_thread(
                    client.request, "GET", f"/v1/jobs/{job_id}/status", job_scope=job_id,
                )
                self.assertEqual(response.body["state"], "OPEN")
                send_allowed.set()

            async def complete():
                return sender.source.statuses.get(job_id, {}).get("state") == "COMPLETE"

            await until(complete)
            self.assertEqual(hashlib.sha256((receiver.download_dir / name).read_bytes()).digest(),
                             hashlib.sha256(raw).digest())
            flow = sender.source.statuses[job_id]["transfer_flow"]
            self.assertEqual(flow["assignments"], [])
            self.assertEqual(flow["links"], [{
                "from": sender.pairing.identity.device_id, "to": receiver.pairing.identity.device_id,
                "kind": kind, "goodput_bps": len(raw) * 4, "measured_at": "2026-12-17T07:00:00.000Z",
            }])
            receiver.adapters = original_adapter
            self.assertTrue(any(event["kind"] == "FILE_VERIFIED" for event in flow["events"]))
            self.assertEqual(next(item for item in flow["nodes"] if item["role"] == "TARGET")["held_batches"], [0])

        async def run():
            await a.start()
            await b.start()
            try:
                await transfer(b, a, "from-b.txt", "lan")
                await transfer(a, b, "from-a.txt", "wan", unpair=True)
                self.assertEqual(croc.spawns["A", "TX"], 1)
                self.assertEqual(croc.spawns["B", "TX"], 1)
            finally:
                await asyncio.gather(a.stop(), b.stop())

        asyncio.run(run())

    def test_canceled_pending_job_stays_canceled_after_the_controller_stops(self):
        # Regression: a job canceled before the target accepted kept showing OPEN,
        # PENDING and "controller offline" once the idle embedded controller stopped.
        croc = self.paired_adapters()
        a, b = self.paired_node(self.a, "A", croc), self.paired_node(self.b, "B", croc)

        async def run():
            await a.start()
            await b.start()
            try:
                path = self.root / "cancel-me.txt"
                path.write_bytes(b"x" * 4096)
                job_id = (await a.create_job(path, [b.pairing.identity.device_id]))["job_id"]
                async with asyncio.timeout(20):
                    while not (await b.snapshot())["offers"]:
                        await asyncio.sleep(0.1)
                await a.cancel_job(job_id)

                def view(snapshot):
                    return next(job for job in snapshot["jobs"] if job["job_id"] == job_id)

                for snapshot in (await a.snapshot(),):
                    job = view(snapshot)
                    self.assertEqual(job["state"], "CANCELED")
                    self.assertEqual(job["progress"]["outcome"], "canceled")
                    self.assertEqual(job["progress"]["connection"], "ok")
                    self.assertEqual([target["state"] for target in job["targets"]], ["REVOKED"])
                    self.assertEqual(job["targets"][0]["progress"]["outcome"], "closed")
                # The embedded controller stops after 8 idle seconds; the view must not change.
                await a._stop_controller()
                job = view(await a.snapshot())
                self.assertEqual(job["state"], "CANCELED")
                self.assertEqual(job["progress"]["connection"], "ok")
                self.assertEqual(job["targets"][0]["progress"]["connection"], "ok")
            finally:
                await asyncio.gather(a.stop(), b.stop())

        asyncio.run(run())

    def test_target_recovers_a_receipt_whose_response_was_lost(self):
        croc = self.paired_adapters()
        a, b = self.paired_node(self.a, "A", croc), self.paired_node(self.b, "B", croc)
        source = self.root / "lost-receipt.txt"
        raw = b"Verify before sending a receipt" * 1024
        source.write_bytes(raw)
        requests = []
        responses = []
        recovery_clients = []
        request = TargetClient.request

        def lose_first_receipt_response(client, method, path, **kwargs):
            if client.node is not b or method != "POST" or not path.endswith("/receipt"):
                return request(client, method, path, **kwargs)
            requests.append((kwargs["key"], kwargs["body"]))
            response = request(client, method, path, **kwargs)
            responses.append(response.body)
            if len(responses) == 1:
                package = CredentialPackage.parse(client.saved()["private"])
                peer = b.pair(a.pairing.identity.device_id)
                recovery_clients.append(b.remote_client(peer, package.token))
                a.pairing.revoke(b.pairing.identity.device_id)
                a.runtime.tick()
                a.pairing.set_job_dial_keys(frozenset(a.runtime.dial_keys()))
                raise ControllerUnavailable("Receipt response lost after commit")
            return response

        async def run():
            await a.start()
            await b.start()
            try:
                result = await a.create_job(source, [b.pairing.identity.device_id])
                self.assertTrue(result["published"])
                job_id = result["job_id"]
                async with asyncio.timeout(15):
                    while not (offers := (await b.snapshot())["offers"]):
                        await asyncio.sleep(0.05)
                    await b.decide_offer(offers[0]["offer_id"], "ACCEPT", False)
                    while not b.store.local_job(job_id)["closed"]:
                        await asyncio.sleep(0.05)
                    while a.source.statuses.get(job_id, {}).get("state") != "COMPLETE":
                        await asyncio.sleep(0.05)
                view = next(job for job in (await b.snapshot())["jobs"] if job["job_id"] == job_id)
                self.assertEqual(view["state"], "COMPLETE")
                self.assertEqual(view["progress"]["receipt"], "sent")
                self.assertTrue(view["progress"]["file_verified"])
                self.assertEqual((b.download_dir / source.name).read_bytes(), raw)
                self.assertGreaterEqual(len(requests), 2)
                self.assertTrue(all(item == requests[0] for item in requests))
                self.assertEqual(responses, [responses[0]] * len(responses))
                self.assertEqual(a.source.statuses[job_id]["targets"][0]["receipt"], responses[0])
                self.assertFalse(a.runtime.authority_path(job_id).exists())

                client = recovery_clients[0]
                receipt_path = f"/v1/jobs/{job_id}/receipt"
                key, body = requests[0]
                for invalid_client, method, path, request_key, payload, status in (
                    (client, "POST", receipt_path, str(uuid4()), body, 404),
                    (client, "POST", receipt_path, key, {**body, "size": body["size"] + 1}, 409),
                    (client.with_token(secrets.token_hex(32)), "POST", receipt_path, key, body, 404),
                    (client, "GET", f"/v1/jobs/{job_id}/status", None, None, 404),
                ):
                    with self.subTest(method=method, status=status):
                        with self.assertRaises(ControllerError) as denied:
                            await asyncio.to_thread(invalid_client.request, method, path, job_scope=job_id,
                                                    key=request_key, body=payload)
                        self.assertEqual(denied.exception.status, status)
            finally:
                await asyncio.gather(a.stop(), b.stop())

            restarted = self.paired_node(self.a, "A", croc)
            try:
                self.assertTrue(restarted.store.local_job(job_id)["closed"])
                await restarted.tick()
                self.assertIsNotNone(restarted._controller)

                # The usual idle delay has passed, but the receipt is still recent.
                restarted._idle_since = time.monotonic() - CONTROLLER_IDLE_S - 1
                await restarted.tick()
                source_peer = b.pair(a.pairing.identity.device_id)
                replay_client = b.remote_client(source_peer, client.token)
                replay = await asyncio.to_thread(replay_client.request, "POST", receipt_path,
                                                 body=body, key=key, job_scope=job_id)
                self.assertEqual(replay.body, responses[0])

                expired = restarted.runtime.clock() + HEARTBEAT_TIMEOUT_MS + 1
                restarted.runtime.clock = lambda: expired
                await restarted.tick()
                self.assertIsNone(restarted._controller)
                await restarted.tick()
                self.assertIsNone(restarted._controller)
            finally:
                await restarted.stop()

        with patch.object(TargetClient, "request", lose_first_receipt_response):
            asyncio.run(run())

    def test_loopback_upload_and_accept_after_the_sender_restarts(self):
        croc = self.paired_adapters()

        def launch(manager, name):
            server = NodeServer(lambda: self.paired_node(manager, name, croc))
            self.addCleanup(server.close)
            return server, Browser(server.port).open()

        source, a = launch(self.a, "A")
        target, b = launch(self.b, "B")
        self.assertEqual(a.request("GET", "/api/health")[1]["mode"], "paired")
        a.post("/api/device/name", {"display_name": "Nguồn kiểm thử"})
        raw = b"Paired upload" * 1024
        status, result, _ = a.request("POST", "/api/jobs/upload", raw, extra_headers={
            "X-Ratatoss-File-Name": "restart.txt",
            "X-Ratatoss-Targets": json.dumps([self.b.identity.device_id]),
        })
        self.assertEqual(status, 200)
        self.assertTrue(result["published"])
        job_id = result["job_id"]
        original_offer = wait(lambda: b.state()["offers"])[0]
        self.assertEqual(original_offer["source_name"], "Nguồn kiểm thử")

        source.close()
        self.assertFalse(source.thread.is_alive())
        restarted, a = launch(self.a, "A")
        wait(lambda: restarted.agent.source.online)
        b.post(f"/api/offers/{original_offer['offer_id']}/decision",
               {"decision": "ACCEPT", "allow_forward": False})
        wait(lambda: any(job["job_id"] == job_id and job["state"] == "COMPLETE" for job in a.state()["jobs"]))
        self.assertEqual((target.agent.download_dir / "restart.txt").read_bytes(), raw)

    def test_loopback_upload_starts_embedded_controller_without_console_streams(self):
        croc = self.paired_adapters()
        source = NodeServer(lambda: self.paired_node(self.a, "A", croc))
        self.addCleanup(source.close)
        target = NodeServer(lambda: self.paired_node(self.b, "B", croc))
        self.addCleanup(target.close)
        a = Browser(source.port).open()
        b = Browser(target.port).open()

        raw = b"No console controller" * 512
        with patch.object(sys, "stdout", None), patch.object(sys, "stderr", None):
            status, result, _ = a.request("POST", "/api/jobs/upload", raw, extra_headers={
                "X-Ratatoss-File-Name": "noconsole.txt",
                "X-Ratatoss-Targets": json.dumps([self.b.identity.device_id]),
            })
        self.assertEqual(status, 200)
        self.assertTrue(result["published"])
        self.assertIsNotNone(source.agent._controller)
        offers = wait(lambda: b.state()["offers"])
        self.assertEqual(offers[0]["source_device_id"], self.a.identity.device_id)
        self.assertEqual(offers[0]["file_name"], "noconsole.txt")
        self.assertEqual(offers[0]["size_bytes"], len(raw))
        self.assertEqual(offers[0]["state"], "PENDING")

    def test_loopback_upload_does_not_mask_internal_value_error_as_invalid_request(self):
        croc = self.paired_adapters()
        source = NodeServer(lambda: self.paired_node(self.a, "A", croc))
        self.addCleanup(source.close)
        a = Browser(source.port).open()

        raw = b"Upload validation" * 64
        bad_status, bad_body, _ = a.request("POST", "/api/jobs/upload", raw, extra_headers={
            "X-Ratatoss-File-Name": "bad-header.txt",
            "X-Ratatoss-Targets": "not-json",
        })
        self.assertEqual(bad_status, 400)
        self.assertEqual(bad_body["error"]["code"], "INVALID_REQUEST")

        with patch.object(source.agent, "create_job", new=AsyncMock(side_effect=ValueError("internal boom"))):
            status, body, _ = a.request("POST", "/api/jobs/upload", raw, extra_headers={
                "X-Ratatoss-File-Name": "internal-error.txt",
                "X-Ratatoss-Targets": json.dumps([self.b.identity.device_id]),
            })
        self.assertEqual(status, 500)
        error_code = (body.get("error") or {}).get("code") if isinstance(body, dict) else None
        self.assertNotEqual(error_code, "INVALID_REQUEST")

    def test_roster_update_is_bound_to_this_member_job_and_prior_records(self):
        c = self.node("C", 13)
        roster_keys = {manager.identity.device_id: secrets.token_hex(32) for manager in (self.b, c)}

        def member(manager):
            identity = manager.identity
            return Member(identity.device_id, identity.listen_public, identity.dial_public,
                          identity.derp_home_region, secret_digest(secrets.token_hex(32)))

        source, b, c = (member(manager) for manager in (self.a, self.b, c))
        first = Roster(str(uuid4()), "ab" * 32, "bc" * 32, source.device_id, 1, (source,))
        only_c = first.add(c)
        both = only_c.add(b)
        self.assertEqual(first.verify_update(both.tagged(roster_keys), b, roster_keys[b.device_id]), both)
        with self.assertRaises(ValueError):
            first.verify_update(only_c.tagged({c.device_id: roster_keys[c.device_id]}), b, roster_keys[b.device_id])
        with self.assertRaises(ValueError):
            first.verify_update(replace(both, job_id=str(uuid4())).tagged(roster_keys), b, roster_keys[b.device_id])
        with self.assertRaises(ValueError):
            only_c.verify_update(first.add(replace(c, derp_home_region=14)).add(b).tagged(roster_keys),
                                 b, roster_keys[b.device_id])
        with self.assertRaises(ValueError):
            first.verify_update(both.tagged(roster_keys), b, roster_keys[c.device_id])
