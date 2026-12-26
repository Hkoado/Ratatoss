import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from starlette.requests import Request

from ratatoss.agent import AgentError, NodeAgent
from ratatoss.app import create_app
from ratatoss.controller_client import ControllerError
from ratatoss.paired_node import TargetClient
from ratatoss.store import NodeStore
from test_node_offer_manifest import _make_manifest, _make_offer


class AdvanceRelayNodeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = self.enterContext(NodeStore(root))
        self.offer = _make_offer(_make_manifest(b"abc"))
        self.offer_id = self.offer["offer_id"]
        self.job_id = self.offer["job_id"]
        self.agent = self.new_agent()

    def new_agent(self):
        agent = NodeAgent(self.store, None, adapters=lambda _: None, budgets={}, max_source_bytes=1024,
                          load_saved_credentials=False, download_dir=self.store.root / "received")
        agent._call = AsyncMock(return_value=SimpleNamespace(body=self.offer, raw=json.dumps(self.offer).encode()))
        return agent

    async def post_decision(self, **choice):
        app = create_app(agent=self.agent)
        endpoint = next(route.endpoint for route in app.routes if route.path == "/api/offers/{offer_id}/decision")

        async def receive():
            return {"type": "http.request", "body": json.dumps({
                "decision": "ACCEPT", "allow_forward": False, **choice,
            }).encode()}

        return await endpoint(Request({
            "type": "http", "headers": [(b"content-type", b"application/json")],
            "path_params": {"offer_id": self.offer_id},
        }, receive))

    async def test_unchecked_choice_accepts_on_a_strict_legacy_controller(self):
        async def accept(_method, _path, *, key, body):
            if body.keys() != {"decision", "manifest_sha256", "allow_forward"}:
                raise AgentError("INVALID_REQUEST", status=400)
            return {"state": "ACCEPTED"}

        self.agent._action = AsyncMock(side_effect=accept)
        self.assertEqual((await self.post_decision(advance_relay=False)).status_code, 200)

    async def test_checked_choice_survives_a_retry_and_paired_prepare(self):
        self.agent._action = AsyncMock(side_effect=AgentError("CONTROLLER_UNAVAILABLE", status=503))
        self.assertEqual((await self.post_decision(advance_relay=True)).status_code, 503)
        attempt = self.agent._action.call_args.kwargs
        self.assertTrue(attempt["body"]["advance_relay"])

        self.agent = self.new_agent()
        self.agent._action = AsyncMock(return_value={"state": "ACCEPTED"})
        self.assertEqual((await self.post_decision()).status_code, 200)
        self.assertEqual(self.agent._action.call_args.kwargs, attempt)

        client = TargetClient(SimpleNamespace(store=self.store), self.offer["source_device_id"], self.job_id)
        with patch.object(client, "pair_request", side_effect=[None, ControllerError(409, "TEST_STOP")]) as send:
            with self.assertRaises(ControllerError):
                client.prepare(self.store.local_job(self.job_id))
        self.assertEqual(send.call_args_list[0].kwargs, attempt)

    async def test_first_relay_assignment_loads_new_confirmation_before_starting(self):
        self.agent._action = AsyncMock(return_value={"state": "ACCEPTED"})
        self.assertEqual((await self.post_decision(advance_relay=True)).status_code, 200)
        self.agent.reconciled.add(self.job_id)
        self.agent.relay_links = frozenset({"relay"})
        self.agent.budgets["relay"] = None
        self.agent.adapters = lambda _: object()
        self.agent._call = AsyncMock(return_value={
            "state": "OPEN", "target": {"relay_confirmations": ["relay"]},
        })
        self.agent._receive = AsyncMock()
        assignment_id = str(uuid4())
        await self.agent._accept_assignment({
            "assignment_id": assignment_id, "job_id": self.job_id, "batch_id": 0, "role": "RX",
            "state": "OFFERED", "relay_profile": "relay", "manifest_sha256": self.offer["manifest_sha256"],
        }, self.agent.clock())
        self.agent._call.assert_awaited_once_with("GET", f"/v1/jobs/{self.job_id}/status")
        await self.agent.workers[assignment_id].task
        self.agent._receive.assert_awaited_once()
