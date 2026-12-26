"""Drive the existing transfer agent for each sender in paired mode."""

import asyncio
import json
import logging
import socket
import time
from contextlib import closing, suppress
from pathlib import Path
from uuid import uuid4

import uvicorn

from .agent import AgentError, NodeAgent, is_uuid4, offer_acceptance
from .controller_client import (
    ControllerClient, ControllerConnectionUnavailable, ControllerError, ControllerUnavailable, DerpUnavailable,
)
from .database import NODE_DATABASE_NAME, open_database
from .embedded_controller import CONTROL_PORT, EmbeddedRuntime, profiles_for, write_private_json
from .job_roster import CredentialPackage, Roster
from .link import LinkError
from .node_config import Credentials, DEFAULT_MAX_SOURCE_BYTES, LinkBudget, NodeConfig, RelayLink
from .pair_store import get_pair, list_pairs
from .pairing import PairingError, display_name_of
from .store import NodeStore
from .transport import direct_only_sha256, sha256_file

LOGGER = logging.getLogger(__name__)
BATCH_SIZE = 8 * 1024**2
# One session transfers per direction. The controller fills the second slot only
# to open the next session early or to continue beside a slow device (#180).
SESSION_SLOTS = 2
CONTROLLER_IDLE_S = 8
# Conservative planning inputs, not telemetry or goodput measurements.
LINK_BUDGET = LinkBudget(1_000_000, 30_000, 5_000, 10_000, 180_000)


def from_installation(data_dir, pairing, direct_croc):
    links = {}
    direct_croc = Path(direct_croc) if direct_croc is not None else None
    usable = False
    if (pin := direct_only_sha256()) and direct_croc is not None:
        with suppress(OSError):
            usable = sha256_file(direct_croc) == pin
    if usable:
        relay = pairing.channel.relay
        links["direct"] = RelayLink(LINK_BUDGET, relay, None, "derp", True)
        links["relay"] = RelayLink(LINK_BUDGET, relay, None, public_relay=True)
    config = NodeConfig("", croc_executable=pairing.channel.executable, links=links,
                        direct_only_executable=direct_croc)
    return PairedNode(NodeStore(data_dir), pairing, config.budgets(),
                      config.croc_adapters(data_dir / "croc-work", measure_routes=True))


class PairedAgent(NodeAgent):
    def __init__(self, node, *, role, job_id=None):
        super().__init__(node.store, None, adapters=node.adapters, budgets=node.budgets,
                         relay_links=frozenset(node.budgets) - {"direct"}, batch_size=BATCH_SIZE,
                         max_source_bytes=node.max_source_bytes, download_dir=node.download_dir,
                         load_saved_credentials=False)
        self.node = node
        self.role = role
        self.job_id = job_id
        self.peer_id = None
        self.consent_lock = asyncio.Lock()
        self.credentials = Credentials(node.pairing.identity.device_id, "", node.display_name())

    def owns_job(self, job):
        if self.role == "TARGET":
            return job["job_id"] == self.job_id and job["role"] == "TARGET"
        return job["role"] == "SOURCE" and job["source_device_id"] == self.credentials.device_id

    def _open_jobs(self):
        if self.role == "SOURCE":
            return list(self.store.list_open_jobs(source_device_id=self.credentials.device_id))
        job = self.store.local_job(self.job_id)
        return [job] if job is not None and not job["closed"] and self.owns_job(job) else []

    def _free(self, role):
        return self.node.free_slots(role)

    def active_assignment_ids(self):
        return [worker.assignment_id for agent in self.node.agents()
                if agent.peer_id == self.peer_id
                for worker in agent.workers.values()]

    async def _refresh_status(self, **_kwargs):
        await super()._refresh_status(discover=False)

    def _job_view(self, job):
        view = super()._job_view(job)
        flow = self.statuses.get(job["job_id"], {}).get("transfer_flow")
        if flow is not None:
            if not self.online:
                flow = {**flow, "assignments": [], "nodes": [
                    {**node, "connection": "stale"} for node in flow["nodes"]
                ]}
            view["transfer_flow"] = flow
        return view

    async def _pending_receipt(self, job_id):
        events = await asyncio.to_thread(self.store.pending_events, job_id)
        return next((event for event in events if event["event_kind"] == "RECEIPT"
                     and event["first_sent_at_ms"] is not None), None)

    async def _close_missing_job(self, job_id):
        # A status request can race with a receipt that closes the job. Let
        # _prepare_target confirm the receipt before dropping the outbox.
        if self.role != "TARGET" or await self._pending_receipt(job_id) is None:
            await super()._close_missing_job(job_id)

    async def _retry_receipt(self, job_id):
        receipt = await self._pending_receipt(job_id)
        if receipt is not None:
            await self._call("POST", f"/v1/jobs/{job_id}/receipt",
                             body=json.loads(receipt["payload_json"]), key=receipt["request_key"])
            self._record_receipt(job_id)

    def _record_receipt(self, job_id):
        status = self.statuses.setdefault(job_id, {})
        status["state"] = "COMPLETE"
        status["target"] = dict(status.get("target", {}), receipt=True)

    def publication_path(self, job_id):
        return self.store.root / "publications" / f"{job_id}.json"

    async def prepare_publication(self, job_id, target_ids):
        await asyncio.to_thread(write_private_json, self.publication_path(job_id), {"target_device_ids": target_ids})

    def discard_publication(self, job_id):
        self.publication_path(job_id).unlink(missing_ok=True)

    async def _publish(self, job_id):
        try:
            await super()._publish(job_id)
        finally:
            if job_id not in self.unpublished:
                self.discard_publication(job_id)

    async def cancel_job(self, job_id):
        result = await super().cancel_job(job_id)
        self.discard_publication(job_id)
        return result


class TargetClient:
    def __init__(self, node, peer_id, job_id):
        self.node = node
        self.peer_id = peer_id
        self.job_id = job_id
        self.path = node.store.root / "received-rosters" / f"{job_id}.json"

    def saved(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def pair_request(self, method, path, **kwargs):
        pair = self.node.pair(self.peer_id)
        token = self.node.pairing.credentials.bearer(self.peer_id)
        if pair is None or pair.state != "ACTIVE" or token is None:
            raise ControllerError(409, "PAIR_REVOKED")
        return self.node.remote_client(pair, token).request(method, path, **kwargs)

    def prepare(self, job):
        saved = self.saved()
        if saved is None:
            # The local consent and its idempotency key were already committed
            # by NodeAgent. Retry the decision and package fetch after a crash.
            self.pair_request("POST", f"/v1/offers/{job['offer_id']}/decision", key=job["consent_request_key"],
                              body=offer_acceptance(job["manifest"].manifest_sha256(), job["allow_forward"],
                                                    job["advance_relay"]))
            response = self.pair_request("POST", f"/v1/jobs/{self.job_id}/credentials")
            package = CredentialPackage.parse(response.body)
            own = self.node.pairing.identity
            pair = self.node.pair(self.peer_id)
            source = next(member for member in package.roster.members if member.device_id == self.peer_id)
            if (package.roster.job_id != self.job_id or package.roster.source_device_id != self.peer_id
                    or package.roster.manifest_sha256 != job["manifest"].manifest_sha256()
                    or package.member.device_id != own.device_id
                    or (package.member.listen_public_key, package.member.dial_public_key,
                        package.member.derp_home_region) != (own.listen_public, own.dial_public, own.derp_home_region)
                    or pair is None
                    or (source.listen_public_key, source.dial_public_key, source.derp_home_region) != (
                        pair.listen_public_key, pair.dial_public_key, pair.derp_home_region)):
                raise ControllerUnavailable("INVALID_ROSTER")
            saved = {"private": package.to_dict(), "published": None}
            write_private_json(self.path, saved)
        self.update_roster(saved)

    def update_roster(self, saved):
        package = CredentialPackage.parse(saved["private"])
        if saved["published"] is None:
            previous = package.roster
        else:
            previous = Roster.parse({key: value for key, value in saved["published"].items() if key != "roster_tags"})
        source = next(member for member in previous.members if member.device_id == self.peer_id)
        response = self.node.remote_client(source, package.token).post(f"/v1/jobs/{self.job_id}/roster")
        if response == saved["published"]:
            return
        previous.verify_update(response, package.member, package.roster_key)
        write_private_json(self.path, {**saved, "published": response})

    def request(self, method, path, **kwargs):
        saved = self.saved()
        if path.endswith("/decision") or saved is None and method == "GET" and path.startswith("/v1/offers/"):
            return self.pair_request(method, path, **kwargs)
        if saved is None:
            raise ControllerUnavailable("JOB_CREDENTIALS_PENDING")
        package = CredentialPackage.parse(saved["private"])
        source = next(member for member in package.roster.members if member.device_id == self.peer_id)
        return self.node.remote_client(source, package.token).request(method, path, job_scope=self.job_id, **kwargs)


class _LinkedControllerClient(ControllerClient):
    def __init__(self, port, token, link, region):
        super().__init__(f"http://127.0.0.1:{port}", token=token, allow_http=True, timeout=3)
        self.link = link
        self.region = region

    def request(self, *args, **kwargs):
        try:
            return super().request(*args, **kwargs)
        except ControllerConnectionUnavailable:
            probe = getattr(self.link, "derp_unreachable", None)
            if probe is not None and probe(self.region):
                raise DerpUnavailable() from None
            raise


class PairedNode:
    mode = "paired"

    def __init__(self, store, pairing, budgets, adapters, *, download_dir=None, poll_s=1.0):
        self.store = store
        self.pairing = pairing
        self.budgets = budgets
        self.adapters = adapters
        self.download_dir = download_dir
        self.poll_s = poll_s
        self.max_source_bytes = DEFAULT_MAX_SOURCE_BYTES
        self.name_path = store.root / "device-name.json"
        self.runtime = EmbeddedRuntime(store.root, pairing, self.display_name, profiles_for(budgets))
        self.source = PairedAgent(self, role="SOURCE")
        self.targets = {}
        self.offers = {}
        self.online_peers = {}
        self.derp_blocked_peers = set()
        self.controller_error = None
        self._controller = None
        self._controller_task = None
        self._task = None
        self._stopping = asyncio.Event()
        self._submit = asyncio.Lock()
        self._decisions = asyncio.Lock()
        self._idle_since = None

    def agents(self):
        return (self.source, *self.targets.values())

    def free_slots(self, role):
        return max(0, SESSION_SLOTS - sum(worker.role == role for agent in self.agents() for worker in agent.workers.values()))

    def _db(self):
        return closing(open_database(self.store.root / NODE_DATABASE_NAME, "node"))

    def pair(self, peer_id):
        with self._db() as db:
            return get_pair(db, peer_id)

    def pairs(self):
        with self._db() as db:
            return list_pairs(db)

    def display_name(self):
        try:
            return display_name_of(json.loads(self.name_path.read_text(encoding="utf-8"))["display_name"])
        except FileNotFoundError:
            return display_name_of(socket.gethostname()[:64] or "Ratatoss")

    async def set_display_name(self, name):
        try:
            value = display_name_of(name)
        except PairingError as exc:
            raise AgentError("INVALID_REQUEST", status=400) from exc
        await asyncio.to_thread(write_private_json, self.name_path, {"display_name": value})
        return {"display_name": value}

    def remote_client(self, member, token):
        try:
            link = self.pairing._link()
            host, port = link.dial(member.listen_public_key, member.derp_home_region, CONTROL_PORT)
        except PairingError as exc:
            if exc.code == DerpUnavailable.code:
                raise DerpUnavailable() from None
            raise ControllerUnavailable("LINK_UNAVAILABLE") from None
        except (LinkError, OSError):
            raise ControllerUnavailable("LINK_UNAVAILABLE") from None
        if host != "127.0.0.1":
            raise ControllerUnavailable("INVALID_LINK_ENDPOINT")
        return _LinkedControllerClient(port, token, link, member.derp_home_region)

    async def start(self):
        self._task = asyncio.create_task(self._run())

    async def stop(self):
        try:
            self._stopping.set()
            if self._task is not None:
                await self._task
            await asyncio.gather(*(agent.stop() for agent in self.agents()))
            await self._stop_controller()
        finally:
            self.store.close()

    async def _ensure_controller(self):
        if self._controller is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(
                self.runtime.app(),
                loop="asyncio",
                http="h11",
                log_config=None,
                proxy_headers=False,
                access_log=False,
                ws="none",
            ))
            self._controller = server
            self._controller_task = asyncio.create_task(asyncio.to_thread(server.run, sockets=[listener]))
            async with asyncio.timeout(5):
                while not server.started:
                    if self._controller_task.done():
                        raise ControllerUnavailable("CONTROLLER_START_FAILED")
                    await asyncio.sleep(0.025)
            self.source.client = ControllerClient(f"http://127.0.0.1:{port}", token=self.runtime.local_bearer,
                                                  allow_http=True)
            await asyncio.to_thread(self.pairing.set_job_service, (CONTROL_PORT, port))
            self.controller_error = None
        except (OSError, TimeoutError, PairingError, LinkError, ControllerUnavailable) as exc:
            await self._stop_controller()
            listener.close()
            self.controller_error = (DerpUnavailable.code if isinstance(exc, PairingError)
                                     and exc.code == DerpUnavailable.code else "CONTROLLER_UNAVAILABLE")
            raise AgentError(self.controller_error, status=503) from None
        except BaseException:
            if self._controller is None:
                listener.close()
            raise

    async def _stop_controller(self):
        if self._controller is None:
            return
        with suppress(PairingError, LinkError, OSError):
            await asyncio.to_thread(self.pairing.set_job_service, None)
        self._controller.should_exit = True
        await self._controller_task
        self._controller = self._controller_task = None
        self.source.client = None
        self.source.online = False
        self.source._next_heartbeat = 0

    async def _run(self):
        while not self._stopping.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOGGER.warning("Paired Node could not update transfer state (%s). Retrying.", type(exc).__name__)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), timeout=self.poll_s)

    def target(self, peer_id, job_id):
        if job_id not in self.targets:
            agent = PairedAgent(self, role="TARGET", job_id=job_id)
            agent.peer_id = peer_id
            agent.client = TargetClient(self, peer_id, job_id)
            self.targets[job_id] = agent
        return self.targets[job_id]

    async def _run_target(self, job):
        agent = self.target(job["source_device_id"], job["job_id"])
        async with agent.consent_lock:
            ready = await self._prepare_target(agent, job)
        if ready:
            await agent.tick()
        else:
            agent._reap_expired_workers()

    async def _prepare_target(self, agent, job):
        try:
            await asyncio.to_thread(agent.client.prepare, job)
        except ControllerError as exc:
            agent.online = False
            expired = exc.status == 410 and exc.code == "EXPIRED"
            if expired or (exc.status in (404, 409) and exc.code in ("PAIR_REVOKED", "NOT_FOUND", "STATE_CONFLICT")):
                job_id = job["job_id"]
                if not expired:
                    try:
                        await agent._retry_receipt(job_id)
                    except ControllerUnavailable:
                        return False
                    except ControllerError as retry_error:
                        if retry_error.status != 404:
                            return False
                status = agent.statuses.setdefault(job_id, {})
                delivered = bool((status.get("target") or {}).get("receipt"))
                status["state"] = "COMPLETE" if delivered else "CANCELED"
                if expired or exc.code == "PAIR_REVOKED":
                    agent.job_errors[job_id] = exc.code
                await agent._stop_job_workers(job_id)
                await asyncio.to_thread(self.store.close_job, job_id)
                agent.client.path.unlink(missing_ok=True)
        except ControllerUnavailable as exc:
            agent.online = False
            agent.last_error = exc.code
        except (OSError, ValueError):
            agent.online = False
            agent.last_error = "CONTROLLER_UNAVAILABLE"
        else:
            return True
        return False

    async def _discover(self, pair):
        if pair.state != "ACTIVE":
            return
        token = self.pairing.credentials.bearer(pair.device_id)
        if not token:
            return
        try:
            response = await asyncio.to_thread(
                lambda: self.remote_client(pair, token).get("/v1/offers"),
            )
        except (ControllerError, ControllerUnavailable) as exc:
            self.online_peers[pair.device_id] = None
            if isinstance(exc, DerpUnavailable):
                self.derp_blocked_peers.add(pair.device_id)
            else:
                self.derp_blocked_peers.discard(pair.device_id)
            return
        self.online_peers[pair.device_id] = True
        self.derp_blocked_peers.discard(pair.device_id)
        self.offers[pair.device_id] = [offer for offer in response["offers"]
                                     if offer["source_device_id"] == pair.device_id
                                     and is_uuid4(offer["offer_id"]) and is_uuid4(offer["job_id"])]

    async def tick(self):
        jobs = await asyncio.to_thread(self.store.list_open_jobs)
        open_sources = [job for job in jobs if self.source.owns_job(job)]
        open_targets = [job for job in jobs if job["role"] == "TARGET" and job["consent"] == "ACCEPT"]
        # The sender can reboot after committing a receipt but before the
        # recipient sees the response. Restore its replay path while it is recent.
        if open_sources or (
            self._controller is None and await asyncio.to_thread(self.runtime.has_recent_receipts)
        ):
            async with self._submit:
                await self._ensure_controller()
                for job in open_sources:
                    job_id = job["job_id"]
                    path = self.source.publication_path(job_id)
                    if path.is_file() and job_id not in self.source.unpublished:
                        publication = json.loads(path.read_text(encoding="utf-8"))
                        self.source.unpublished[job_id] = {
                            **publication, "job_id": job_id, "manifest": json.loads(job["manifest"].to_json()),
                        }
                self._idle_since = None
        elif self._controller is not None:
            self._idle_since = self._idle_since or time.monotonic()
            if time.monotonic() - self._idle_since >= CONTROLLER_IDLE_S:
                async with self._submit:
                    latest = await asyncio.to_thread(self.source._open_jobs)
                    if not latest and not await asyncio.to_thread(self.runtime.has_recent_receipts):
                        await self._stop_controller()
        await asyncio.gather(self.source.tick(), *(self._run_target(job) for job in open_targets),
                             *(self._discover(pair) for pair in await asyncio.to_thread(self.pairs)))
        for path in (self.store.root / "withdrawals").glob("*.json"):
            if not is_uuid4(path.stem):
                continue
            job = await asyncio.to_thread(self.store.local_job, path.stem)
            if job is not None and job["role"] == "TARGET":
                with suppress(AgentError):
                    await self._send_withdrawal(self.target(job["source_device_id"], path.stem), job, path)
        await self._refresh_link_keys(open_targets)

    async def _refresh_link_keys(self, open_targets):
        def current_keys():
            keys = self.runtime.dial_keys() if self._controller is not None else set()
            for job in open_targets:
                agent = self.targets[job["job_id"]]
                saved = agent.client.saved()
                if saved is None:
                    continue
                package = CredentialPackage.parse(saved["private"])
                document = saved["published"]
                roster = (package.roster if document is None else
                          Roster.parse({key: value for key, value in document.items() if key != "roster_tags"}))
                keys.update(member.dial_public_key for member in roster.members
                            if member.device_id != self.pairing.identity.device_id)
            self.pairing.set_job_dial_keys(frozenset(keys))
        await asyncio.to_thread(current_keys)

    async def create_job(self, path, targets):
        if "direct" not in self.budgets:
            raise AgentError("TRANSPORT_UNAVAILABLE", "Máy này chưa có bộ truyền tệp Croc.", 503)
        pairs = {pair.device_id for pair in await asyncio.to_thread(self.pairs) if pair.state == "ACTIVE"}
        if not set(targets) <= pairs:
            raise AgentError("NOT_PAIRED", status=409)
        async with self._submit:
            await self._ensure_controller()
            self._idle_since = None
            return await self.source.create_job(path, targets)

    async def cancel_job(self, job_id):
        job = await asyncio.to_thread(self.store.local_job, job_id)
        if job is None or not self.source.owns_job(job):
            raise AgentError("NOT_FOUND", status=404)
        async with self._submit:
            await self._ensure_controller()
            return await self.source.cancel_job(job_id)

    async def retry_delivery(self, job_id, file_name):
        job = await asyncio.to_thread(self.store.local_job, job_id)
        if job is None:
            raise AgentError("NOT_FOUND", status=404)
        if job["role"] != "TARGET":
            raise AgentError("STATE_CONFLICT", "Lượt nhận hiện không thể lưu lại với tên khác.")
        agent = self.target(job["source_device_id"], job_id)
        return await agent.retry_delivery(job_id, file_name)

    async def _offer_agent(self, offer_id):
        job = await asyncio.to_thread(self.store.local_job_for_offer, offer_id)
        if job is not None:
            return self.target(job["source_device_id"], job["job_id"]), job
        for peer, offers in self.offers.items():
            for offer in offers:
                if offer["offer_id"] == offer_id:
                    return self.target(peer, offer["job_id"]), None
        raise AgentError("NOT_FOUND", status=404)

    async def decide_offer(self, offer_id, decision, allow_forward, advance_relay=False):
        if decision == "ACCEPT" and "direct" not in self.budgets:
            raise AgentError("TRANSPORT_UNAVAILABLE", "Máy này chưa có bộ truyền tệp Croc.", 503)
        async with self._decisions:
            agent, job = await self._offer_agent(offer_id)
            if job is not None and job["consent"] == "ACCEPT" and decision == "ACCEPT":
                async with agent.consent_lock:
                    try:
                        await asyncio.to_thread(agent.client.prepare, job)
                    except ControllerError as exc:
                        raise AgentError(exc.code, exc.message, exc.status) from None
                    except ControllerUnavailable as exc:
                        raise AgentError(exc.code, status=503) from None
                    except (OSError, ValueError):
                        raise AgentError("CONTROLLER_UNAVAILABLE", status=503) from None
                return {"offer_id": offer_id, "job_id": job["job_id"], "state": "ACCEPTED"}
            async with agent.consent_lock:
                return await agent.decide_offer(offer_id, decision, allow_forward, advance_relay)

    async def confirm_relay(self, offer_id, profile):
        agent, _job = await self._offer_agent(offer_id)
        return await agent.confirm_relay(offer_id, profile)

    async def withdraw_offer(self, offer_id):
        agent, job = await self._offer_agent(offer_id)
        if job is None or job["consent"] not in ("ACCEPT", "WITHDRAW"):
            raise AgentError("STATE_CONFLICT")
        return await self._send_withdrawal(agent, job, self.store.root / "withdrawals" / f"{job['job_id']}.json")

    async def _send_withdrawal(self, agent, job, path):
        async with agent.consent_lock:
            try:
                withdrawal = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                withdrawal = {"request_key": str(uuid4()), "allow_forward": job["allow_forward"]}
                await asyncio.to_thread(write_private_json, path, withdrawal)
            if job["consent"] == "ACCEPT" and not job["closed"]:
                await asyncio.to_thread(self.store.withdraw_target, job["job_id"])
                await agent._stop_job_workers(job["job_id"])
            offer_id = job["offer_id"]
            try:
                key = withdrawal["request_key"]
                if agent.client.saved() is None:
                    offer_path = f"/v1/offers/{offer_id}"
                    offer = await asyncio.to_thread(agent.client.pair_request, "GET", offer_path)
                    if offer.body["state"] == "PENDING":
                        await asyncio.to_thread(agent.client.pair_request, "POST", offer_path + "/decision",
                                                body={"decision": "DECLINE"}, key=key)
                    elif offer.body["state"] == "ACCEPTED":
                        await asyncio.to_thread(agent.client.prepare, {**job, "allow_forward": withdrawal["allow_forward"]})
                if agent.client.saved() is not None:
                    await agent._action("POST", f"/v1/offers/{offer_id}/withdraw", key=key)
            except ControllerError as exc:
                if exc.status not in (404, 409, 410):
                    raise AgentError(exc.code, exc.message, exc.status) from None
            except (ControllerUnavailable, OSError, ValueError):
                raise AgentError("CONTROLLER_UNAVAILABLE", status=503) from None
            except AgentError as exc:
                if exc.status not in (404, 409, 410):
                    raise
            path.unlink(missing_ok=True)
            agent.client.path.unlink(missing_ok=True)
            await asyncio.to_thread(self.store.close_job, job["job_id"])
            return {"offer_id": offer_id, "state": "WITHDRAWN"}

    async def snapshot(self):
        pair_view = await asyncio.to_thread(self.pairing.state)
        active = set()
        for pair in pair_view["pairs"]:
            if pair["state"] == "ACTIVE":
                active.add(pair["device_id"])
                pair["online"] = self.online_peers.get(pair["device_id"])
        jobs = await asyncio.to_thread(self.store.list_jobs, include_all_open=True)
        views = []
        for job in jobs:
            agent = self.source if self.source.owns_job(job) else self.targets.get(job["job_id"])
            if agent is None:
                continue
            if not job["closed"] or job["job_id"] in agent.statuses:
                views.append(agent._job_view(job))
        local_offers = {job["offer_id"]: job for job in jobs if job["offer_id"]}
        offers = []
        for peer, items in tuple(self.offers.items()):
            for offer in items:
                local = local_offers.get(offer["offer_id"])
                accepted = local is not None and local["consent"] == "ACCEPT" and not local["closed"]
                if not accepted and offer["state"] != "PENDING":
                    continue
                state = "ACCEPTED" if accepted else "PENDING" if peer in active else "REVOKED"
                space = await self.source._offer_space(offer["size"]) if state == "PENDING" else None
                offers.append({
                    "offer_id": offer["offer_id"], "source_device_id": peer,
                    "source_name": offer["source_display_name"], "file_name": offer["file_name"],
                    "size_bytes": offer["size"], "expires_at": offer["expires_at"], "state": state,
                    "save_location": local["delivery_path"] if local else None, "reason": None, "ui": "idle",
                    "allow_forward": bool(local and local["allow_forward"]), "can_act": state != "REVOKED",
                    "advance_relay": bool(local and local["advance_relay"]),
                    "space": space,
                })
        return {"mode": self.mode, "device": {
                    "device_id": self.pairing.identity.device_id, "identity_code": self.pairing.identity.identity_code,
                    "display_name": self.display_name(), "controller": "local",
                    "error": DerpUnavailable.code if active & self.derp_blocked_peers else self.controller_error,
                    "rx_slots": SESSION_SLOTS, "tx_slots": SESSION_SLOTS,
                    "rx_active": SESSION_SLOTS - self.free_slots("RX"),
                    "tx_active": SESSION_SLOTS - self.free_slots("TX"), "links": sorted(self.budgets)},
                "pairs": pair_view["pairs"], "offers": offers, "jobs": views}
