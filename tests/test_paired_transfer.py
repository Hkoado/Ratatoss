"""Paired transfer using real controller HTTP and SQLite, with synthetic transports."""

import asyncio
import hashlib
import json
import secrets
from dataclasses import replace
from uuid import uuid4

from ratatoss.controller_client import ControllerError
from ratatoss.job_roster import CredentialPackage, Member, Roster, secret_digest
from ratatoss.paired_node import PairedNode
from ratatoss.store import NodeStore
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

        async def transfer(sender, receiver, name, *, unpair=False):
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
            self.assertTrue(any(event["kind"] == "FILE_VERIFIED" for event in flow["events"]))
            self.assertEqual(next(item for item in flow["nodes"] if item["role"] == "TARGET")["held_batches"], [0])

        async def run():
            await a.start()
            await b.start()
            try:
                await transfer(b, a, "from-b.txt")
                await transfer(a, b, "from-a.txt", unpair=True)
                self.assertEqual(croc.spawns["A", "TX"], 1)
                self.assertEqual(croc.spawns["B", "TX"], 1)
            finally:
                await asyncio.gather(a.stop(), b.stop())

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
