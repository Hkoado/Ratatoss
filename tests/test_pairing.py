"""Direct pairing between two Nodes (ADR 0004 §3) with stand-ins for Croc and ratatoss-link.

The real Croc exchange and sidecar run in packaging/croc-direct/pairing_e2e.py.
"""

import hashlib
import json
import re
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
import http.client
from pathlib import Path
from unittest.mock import patch

from ratatoss import pairing
from ratatoss.database import NODE_DATABASE_NAME, initialize_database, open_database
from ratatoss.identity import identity_code_for, load_or_create_identity, pin_derp_home_region
from ratatoss.link import LinkError
from ratatoss.pair_store import list_pairs, revoke_pair
from ratatoss.pairing import (
    PAIRING_PORT, PAIRING_TTL_MS, CardChannel, CrocCardChannel, PairingError, PairingManager,
    card_bytes, comparison_digits, new_code, normalize_code, parse_card, return_code, session_id,
)


class Rendezvous(CardChannel):
    """In-memory Croc: a sender waits for a receiver with the same code. A receiver
    without a sender gives up after a short wait. Codes that share the 4-symbol room
    but differ fail on both sides, like a failed PAKE."""

    def __init__(self):
        self.lock = threading.Condition()
        self.waiting: dict[str, dict] = {}
        self.codes: list[str] = []

    def send(self, card, code, deadline, cancel):
        slot = {"card": card, "taken": False, "failed": False}
        with self.lock:
            self.codes.append(code)
            self.waiting[code] = slot
            self.lock.notify_all()
            while not slot["taken"] and not slot["failed"]:
                if cancel.is_set() or time.monotonic() >= deadline:
                    self.waiting.pop(code, None)
                    raise PairingError("PAIRING_CODE_FAILED")
                self.lock.wait(timeout=0.05)
            if slot["failed"]:
                raise PairingError("PAIRING_CODE_FAILED")

    def receive(self, code, deadline, cancel):
        with self.lock:
            self.codes.append(code)
            give_up = min(deadline, time.monotonic() + 0.5)
            while True:
                slot = self.waiting.pop(code, None)
                if slot is not None:
                    slot["taken"] = True
                    self.lock.notify_all()
                    return slot["card"]
                for other, pending in list(self.waiting.items()):
                    if other[:4] == code[:4]:
                        pending["failed"] = True
                        del self.waiting[other]
                        self.lock.notify_all()
                        raise PairingError("PAIRING_CODE_FAILED")
                if cancel.is_set() or time.monotonic() >= give_up:
                    raise PairingError("PAIRING_CODE_FAILED")
                self.lock.wait(timeout=0.05)


class FakeNetwork:
    def __init__(self):
        self.links: dict[str, "FakeLink"] = {}


class FakeLink:
    """Stands in for ratatoss-link: dial() opens a loopback proxy that admits each
    connection only while this Node's dial key is allowed by the peer's listener."""

    def __init__(self, network: FakeNetwork, identity):
        self.network = network
        self.identity = identity
        self.services: dict[int, int] = {}
        self.allowed: set[str] = set()
        self.closed_dials: list[str] = []
        self.process = self  # LinkHost checks process.poll()
        self._sockets: list[socket.socket] = []
        network.links[identity.listen_public] = self

    def poll(self):
        return None

    def set_services(self, ports):
        self.services = dict(ports)

    def set_allowed(self, keys):
        self.allowed = set(keys)

    def close_dials(self, peer):
        self.closed_dials.append(peer)

    def dial(self, peer, region, port):
        server = socket.create_server(("127.0.0.1", 0))
        self._sockets.append(server)

        def accept():
            while True:
                try:
                    local, _ = server.accept()
                except OSError:
                    return
                target = self.network.links.get(peer)
                if (target is None or region != target.identity.derp_home_region
                        or self.identity.dial_public not in target.allowed or port not in target.services):
                    local.close()
                    continue
                remote = socket.create_connection(("127.0.0.1", target.services[port]))
                for a, b in ((local, remote), (remote, local)):
                    threading.Thread(target=pump, args=(a, b), daemon=True).start()

        def pump(a, b):
            try:
                while chunk := a.recv(65536):
                    b.sendall(chunk)
                b.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            finally:
                a.close()
                b.close()

        threading.Thread(target=accept, daemon=True).start()
        return "127.0.0.1", server.getsockname()[1]

    def stop(self):
        for sock in self._sockets:
            sock.close()


class FakeLinkHost:
    def __init__(self, network, identity):
        self.identity = identity
        self.link = FakeLink(network, identity)
        self.started = 0

    def get(self):
        self.started += 1
        return self.link

    def stop(self):
        self.link.stop()


class Clock:
    def __init__(self):
        self.now = 1_800_000_000_000

    def __call__(self):
        return self.now


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("condition not reached")


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.network = FakeNetwork()
        self.channel = Rendezvous()
        self.clock = Clock()
        self.a = self.node("A", 11)
        # Each Node runs on its own clock, so one side can expire before the other.
        self.b_clock = Clock()
        self.b = self.node("B", 12, clock=self.b_clock)

    def node(self, name, region, data=None, clock=None):
        data = data or self.root / name
        load_or_create_identity(data)
        identity = pin_derp_home_region(data, region)
        initialize_database(data / NODE_DATABASE_NAME, "node")
        manager = PairingManager(data, self.channel, FakeLinkHost(self.network, identity),
                                 clock_ms=clock or self.clock)
        self.addCleanup(manager.close)
        return manager

    def pairs(self, manager):
        connection = open_database(manager.data_dir / NODE_DATABASE_NAME, "node")
        try:
            return list_pairs(connection)
        finally:
            connection.close()

    def session(self, manager):
        return manager.state()["session"]

    def until(self, manager, status):
        return wait_for(lambda: (self.session(manager) or {}).get("status") == status and self.session(manager))

    def decide(self, manager, decision):
        return manager.decide(self.session(manager)["id"], decision)

    def cancel(self, manager):
        return manager.cancel(self.session(manager)["id"])

    def exchange(self):
        code = self.a.open("Máy A")["session"]["code"]
        self.b.join(code.lower().replace("-", " "), "Máy B")
        return self.until(self.a, "CONFIRM"), self.until(self.b, "CONFIRM")


class CodeAndCardTests(unittest.TestCase):
    def test_code_format_and_normalization(self):
        code = new_code()
        self.assertRegex(code, r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")
        self.assertEqual(normalize_code(" abcd efgh jkmn "), "ABCD-EFGH-JKMN")
        self.assertEqual(normalize_code("oILo-1111-2222"), "0110-1111-2222")
        for bad in ("ABCD-EFGH", "ABCD-EFGH-JKMNP", "ABCU-EFGH-JKMN", None, 12):
            with self.assertRaises(PairingError):
                normalize_code(bad)

    def test_derived_values_are_bound_to_the_secret(self):
        secret, other = bytes(range(32)), bytes(range(1, 33))
        self.assertEqual(return_code(secret), return_code(secret))
        self.assertNotEqual(return_code(secret), return_code(other))
        self.assertNotEqual(return_code(secret)[:4], session_id(secret)[:4])
        a, b = "nodekey:" + "a" * 64, "nodekey:" + "b" * 64
        digits = comparison_digits(secret, a, b)
        self.assertRegex(digits, r"^\d{3} \d{3}$")
        self.assertEqual(digits, comparison_digits(secret, b, a))
        self.assertNotEqual(digits, comparison_digits(other, a, b))

    def test_cards_round_trip_and_reject_anything_unexpected(self):
        with tempfile.TemporaryDirectory() as directory:
            load_or_create_identity(Path(directory))
            identity = pin_derp_home_region(Path(directory), 4)
        secret = os.urandom(32)
        peer, parsed = parse_card(card_bytes(identity, "Máy A", secret), with_secret=True)
        self.assertEqual((peer.listen_public_key, peer.derp_home_region, parsed), (identity.listen_public, 4, secret))
        self.assertNotIn(b"privkey", card_bytes(identity, "Máy A", secret))
        _, none = parse_card(card_bytes(identity, "Máy B", None), with_secret=False)
        self.assertIsNone(none)
        good = json.loads(card_bytes(identity, "Máy A", None))
        for change in ({"extra": 1}, {"format": 2}, {"derp_home_region": 0}, {"display_name": ""},
                       {"listen_public_key": identity.dial_public}):
            with self.assertRaises(PairingError):
                parse_card(json.dumps(good | change).encode(), with_secret=False)
        with self.assertRaises(PairingError):
            parse_card(card_bytes(identity, "Máy A", None), with_secret=True)
        with self.assertRaises(PairingError):
            parse_card(b"x" * 5000, with_secret=False)


class PairingFlowTests(Fixture):
    def test_both_confirm_activates_the_pair_on_both_nodes(self):
        a_view, b_view = self.exchange()
        self.assertEqual(a_view["digits"], b_view["digits"])
        self.assertNotIn("code", a_view)
        self.assertEqual(a_view["peer"]["identity_code"], identity_code_for(self.b.identity.listen_public))
        self.assertEqual(b_view["peer"]["display_name"], "Máy A")
        # The opener writes the allow-list just after it shows CONFIRM.
        wait_for(lambda: self.b.identity.dial_public in self.a.link_host.link.allowed)
        self.assertEqual(self.a.link_host.link.services, {PAIRING_PORT: self.a._server.port})

        self.decide(self.b, "CONFIRM")
        time.sleep(0.3)
        self.assertEqual(self.session(self.b)["status"], "CONFIRM")  # waits for A
        self.decide(self.a, "CONFIRM")
        self.until(self.a, "ACTIVE")
        self.until(self.b, "ACTIVE")
        a_pair, = self.pairs(self.a)
        b_pair, = self.pairs(self.b)
        self.assertEqual((a_pair.state, a_pair.listen_public_key, a_pair.dial_public_key, a_pair.derp_home_region),
                         ("ACTIVE", self.b.identity.listen_public, self.b.identity.dial_public, 12))
        self.assertEqual((b_pair.listen_public_key, b_pair.derp_home_region), (self.a.identity.listen_public, 11))
        self.assertEqual(b_pair.display_name, "Máy A")
        wait_for(lambda: self.b.identity.dial_public in self.a.link_host.link.allowed)
        listed = self.a.state()["pairs"]
        self.assertEqual([(item["display_name"], item["state"]) for item in listed], [("Máy B", "ACTIVE")])

    def test_opener_confirming_first_also_activates(self):
        self.exchange()
        self.decide(self.a, "CONFIRM")
        self.decide(self.b, "CONFIRM")
        self.until(self.a, "ACTIVE")
        self.until(self.b, "ACTIVE")

    def test_joiner_activates_only_after_the_opener_heard_its_confirmation(self):
        # Both confirm while a poll that still carries PENDING is in flight: the opener's
        # CONFIRM in that answer must not activate the joiner, or the opener never learns.
        self.exchange()
        original = self.b._ask_opener
        raced = []

        def ask(session, host, port, decision):
            if decision == "PENDING" and not raced:
                raced.append(True)
                self.decide(self.b, "CONFIRM")
                self.decide(self.a, "CONFIRM")
            return original(session, host, port, decision)

        self.b._ask_opener = ask
        self.until(self.b, "ACTIVE")
        self.until(self.a, "ACTIVE")
        self.assertTrue(raced)
        self.assertEqual([pair.state for pair in self.pairs(self.a)], ["ACTIVE"])

    def test_opener_that_expired_never_lets_the_joiner_activate(self):
        self.exchange()
        self.decide(self.a, "CONFIRM")
        opener_deadline = self.session(self.a)["expires_at_ms"]
        request_opener = self.b._ask_opener

        def ask(session, host, port, decision):
            if decision != "CONFIRM":
                return request_opener(session, host, port, decision)
            # A request already in flight can reach the opener just as it expires.
            # Bypass the fake proxy's admission check to control that ordering.
            self.clock.now = opener_deadline
            return request_opener(session, host, self.a._server.port, decision)

        with patch.object(self.b, "_ask_opener", side_effect=ask):
            self.decide(self.b, "CONFIRM")
            self.until(self.b, "EXPIRED")
        self.until(self.a, "EXPIRED")
        self.assertEqual(self.pairs(self.a), [])
        self.assertEqual(self.pairs(self.b), [])

    def test_joiner_fails_when_the_opener_cannot_store_the_pair(self):
        connection = open_database(self.a.data_dir / NODE_DATABASE_NAME, "node")
        with connection:  # another device already holds B's dial key on A
            connection.execute(
                "INSERT INTO pairs (device_id, display_name, listen_public_key, dial_public_key, derp_home_region, "
                "state, paired_at_ms, revoked_at_ms) VALUES (?, 'Khác', ?, ?, 1, 'ACTIVE', 1, NULL)",
                ("0b5f4d4e-1f35-4c1e-9a52-3d9e1f7c2a11", "nodekey:" + "c" * 64, self.b.identity.dial_public),
            )
        connection.close()
        self.exchange()
        self.decide(self.a, "CONFIRM")
        self.decide(self.b, "CONFIRM")
        self.assertEqual(self.until(self.a, "FAILED")["error"]["code"], "KEY_CONFLICT")
        self.assertEqual(self.until(self.b, "FAILED")["error"]["code"], "PAIRING_PEER_FAILED")
        self.assertEqual(self.pairs(self.b), [])

    def test_a_late_action_from_an_old_view_never_touches_a_newer_session(self):
        old = self.a.open("Máy A")["session"]["id"]
        self.a.cancel(old)
        self.exchange()
        for action in (lambda: self.a.decide(old, "CONFIRM"), lambda: self.a.cancel(old),
                       lambda: self.a.decide("ẞ" * 16, "CONFIRM"), lambda: self.a.cancel("ẞ" * 16)):
            with self.assertRaises(PairingError) as error:
                action()
            self.assertEqual(error.exception.code, "PAIRING_NOT_FOUND")
        current = self.session(self.a)
        self.assertNotEqual(current["id"], old)
        self.assertEqual((current["status"], current["local_decision"]), ("CONFIRM", "PENDING"))

    def test_allow_list_updates_apply_in_order(self):
        # A stale update reads the pairs while B is still ACTIVE, then stalls before writing.
        # The unpair that follows must not be overwritten by that stale list.
        self.exchange()
        self.decide(self.a, "CONFIRM")
        self.decide(self.b, "CONFIRM")
        self.until(self.a, "ACTIVE")
        self.until(self.b, "ACTIVE")
        link = self.a.link_host.link
        original, entered, release = link.set_allowed, threading.Event(), threading.Event()

        def stalled(keys):
            if threading.current_thread().name == "stale-sync":
                entered.set()
                release.wait(5)
            original(keys)

        link.set_allowed = stalled
        stale = threading.Thread(target=self.a._sync_allowed, name="stale-sync")
        stale.start()
        self.assertTrue(entered.wait(5))
        unpair = threading.Thread(target=self.a.revoke, args=(self.b.identity.device_id,))
        unpair.start()
        time.sleep(0.3)
        release.set()
        stale.join(5)
        unpair.join(5)
        self.assertEqual([pair.state for pair in self.pairs(self.a)], ["REVOKED"])
        self.assertNotIn(self.b.identity.dial_public, link.allowed)

    def test_either_side_rejecting_ends_the_session_on_both(self):
        for rejecter in ("opener", "joiner"):
            with self.subTest(rejecter=rejecter):
                self.exchange()
                if rejecter == "opener":
                    self.decide(self.b, "CONFIRM")
                    self.decide(self.a, "REJECT")
                else:
                    self.decide(self.a, "CONFIRM")
                    self.decide(self.b, "REJECT")
                self.until(self.a, "REJECTED")
                self.until(self.b, "REJECTED")
                self.assertEqual(self.pairs(self.a), [])
                self.assertEqual(self.pairs(self.b), [])

    def test_unused_code_is_shown_again_and_a_spent_code_is_never_shown(self):
        first = self.a.open("Máy A")["session"]["code"]
        self.assertEqual(self.a.open("Máy A")["session"]["code"], first)
        self.b.join(first, "Máy B")
        view = self.until(self.a, "CONFIRM")
        self.assertNotIn("code", view)
        with self.assertRaises(PairingError) as error:
            self.a.open("Máy A")
        self.assertEqual(error.exception.code, "PAIRING_BUSY")

    def test_wrong_code_fails_both_sessions_and_the_next_session_has_a_new_code(self):
        code = self.a.open("Máy A")["session"]["code"]
        wrong = code[:5] + ("0000-0000" if code[5:] != "0000-0000" else "1111-1111")
        self.b.join(wrong, "Máy B")
        failed = self.until(self.b, "FAILED")
        self.assertEqual(failed["error"]["code"], "PAIRING_CODE_FAILED")
        self.until(self.a, "FAILED")
        new = self.a.open("Máy A")["session"]["code"]
        self.assertNotEqual(new, code)

    def test_code_without_sender_fails_with_the_generic_error(self):
        self.b.join("ABCD-EFGH-JKMN", "Máy B")
        self.assertEqual(self.until(self.b, "FAILED")["error"]["code"], "PAIRING_CODE_FAILED")

    def test_session_expires_after_the_ttl(self):
        code = self.a.open("Máy A")["session"]["code"]
        wait_for(lambda: code in self.channel.waiting)
        self.clock.now += PAIRING_TTL_MS
        self.until(self.a, "EXPIRED")
        wait_for(lambda: code not in self.channel.waiting)  # Croc of the expired session is gone
        self.b.join(code, "Máy B")
        self.until(self.b, "FAILED")

    def test_confirmation_must_happen_within_the_ttl(self):
        self.exchange()
        self.decide(self.b, "CONFIRM")
        # Both sides pass their TTL; the case where only the opener expires has its own test.
        self.clock.now += PAIRING_TTL_MS
        self.b_clock.now += PAIRING_TTL_MS
        self.until(self.a, "EXPIRED")
        wait_for(lambda: self.session(self.b)["status"] in ("EXPIRED", "REJECTED"))
        self.assertEqual(self.pairs(self.a), [])
        self.assertEqual(self.pairs(self.b), [])

    def test_a_device_cannot_pair_with_itself(self):
        twin = self.node("A-twin", 11, data=self.root / "A-copy")
        twin.link_host.identity = self.a.identity
        code = self.a.open("Máy A")["session"]["code"]
        twin.join(code, "Máy A")
        self.assertEqual(self.until(twin, "FAILED")["error"]["code"], "SELF_PAIR")

    def test_already_paired_devices_cannot_pair_again_until_revoked(self):
        self.exchange()
        self.decide(self.a, "CONFIRM")
        self.decide(self.b, "CONFIRM")
        self.until(self.b, "ACTIVE")
        code = self.a.open("Máy A")["session"]["code"]
        self.b.join(code, "Máy B")
        self.assertEqual(self.until(self.b, "FAILED")["error"]["code"], "ALREADY_PAIRED")

        self.cancel(self.a)
        device = self.b.identity.device_id
        state = self.a.revoke(device)
        self.assertEqual(state["pairs"][0]["state"], "REVOKED")
        self.assertNotIn(self.b.identity.dial_public, self.a.link_host.link.allowed)
        self.assertEqual(self.a.link_host.link.closed_dials, [self.b.identity.listen_public])
        with self.assertRaises(PairingError) as error:
            self.a.revoke(device)
        self.assertEqual(error.exception.code, "NOT_ACTIVE")

        # A's unpair notice reached B, so B is no longer paired either.
        wait_for(lambda: [pair.state for pair in self.pairs(self.b)] == ["REVOKED"])
        self.exchange()
        self.decide(self.a, "CONFIRM")
        self.decide(self.b, "CONFIRM")
        self.until(self.a, "ACTIVE")
        self.assertEqual([pair.state for pair in self.pairs(self.a)], ["ACTIVE"])

    def test_peer_endpoint_refuses_requests_without_the_secret(self):
        a_view, _ = self.exchange()
        session = self.a._current
        sid = session.sid
        for body in ({"session": sid, "decision": "CONFIRM", "mac": "0" * 64},
                     {"session": "0" * 32, "decision": "CONFIRM", "mac": pairing._mac(session.secret, "decision", sid,
                                                                                    "CONFIRM")},
                     {"session": sid, "decision": "ALLOW", "mac": "0" * 64}):
            connection = http.client.HTTPConnection("127.0.0.1", self.a._server.port, timeout=5)
            connection.request("POST", "/v1/pairing", body=json.dumps(body),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
            connection.close()
        self.assertEqual(self.session(self.a)["peer_decision"], "PENDING")

    def test_secrets_and_codes_never_reach_the_state_view(self):
        self.a.open("Máy A")
        state = json.dumps(self.a.state())
        session = self.a._current
        self.assertNotIn(session.secret.hex(), state)
        self.assertNotIn(return_code(session.secret), state)

    def test_cancel_before_a_joiner_arrives(self):
        code = self.a.open("Máy A")["session"]["code"]
        wait_for(lambda: code in self.channel.waiting)
        self.assertEqual(self.cancel(self.a)["session"]["status"], "CANCELED")
        wait_for(lambda: code not in self.channel.waiting)
        self.b.join(code, "Máy B")
        self.until(self.b, "FAILED")

    def test_invalid_input_is_rejected(self):
        for name in ("", " " * 3, "x" * 65, "tab\tname", None):
            with self.assertRaises(PairingError) as error:
                self.a.open(name)
            self.assertEqual(error.exception.code, "INVALID_NAME")
        with self.assertRaises(PairingError):
            self.a.decide("0" * 16, "CONFIRM")
        with self.assertRaises(PairingError):
            self.a.decide("0" * 16, "MAYBE")


class PairTokenTests(Fixture):
    """Pair tokens and unpair notices (ADR 0004 §5, #98 PR 4a)."""

    def paired(self):
        self.exchange()
        self.decide(self.a, "CONFIRM")
        self.decide(self.b, "CONFIRM")
        self.until(self.a, "ACTIVE")
        self.until(self.b, "ACTIVE")

    def issued_hash(self, manager, device_id):
        connection = open_database(manager.data_dir / NODE_DATABASE_NAME, "node")
        try:
            row = connection.execute("SELECT token_sha256 FROM pair_tokens WHERE device_id = ?", (device_id,)).fetchone()
        finally:
            connection.close()
        return None if row is None else row[0]

    def test_each_node_holds_the_bearer_the_other_issued(self):
        self.paired()
        a_id, b_id = self.a.identity.device_id, self.b.identity.device_id
        a_holds, b_holds = self.a.credentials.bearer(b_id), self.b.credentials.bearer(a_id)
        self.assertRegex(a_holds, r"^[0-9a-f]{64}$")
        self.assertNotEqual(a_holds, b_holds)
        self.assertEqual(self.issued_hash(self.b, a_id), hashlib.sha256(bytes.fromhex(a_holds)).digest())
        self.assertEqual(self.issued_hash(self.a, b_id), hashlib.sha256(bytes.fromhex(b_holds)).digest())
        for manager in (self.a, self.b):
            view = json.dumps(manager.state())
            self.assertNotIn(a_holds, view)
            self.assertNotIn(b_holds, view)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.a.credentials.path.stat().st_mode), 0o600)

    def test_cannot_activate_if_the_peer_bearer_cannot_be_saved(self):
        self.exchange()
        self.decide(self.a, "CONFIRM")
        with patch.object(self.a.credentials, "store", side_effect=PermissionError):
            self.decide(self.b, "CONFIRM")
            failed = self.until(self.a, "FAILED")
        self.assertEqual(failed["error"]["code"], "PAIRING_STORAGE_FAILED")
        self.assertEqual(self.until(self.b, "FAILED")["error"]["code"], "PAIRING_PEER_FAILED")
        self.assertEqual(self.pairs(self.a), [])
        self.assertEqual(self.pairs(self.b), [])
        self.assertIsNone(self.issued_hash(self.a, self.b.identity.device_id))

    def test_unpair_reaches_the_other_device(self):
        self.paired()
        self.a.revoke(self.b.identity.device_id)
        wait_for(lambda: [pair.state for pair in self.pairs(self.b)] == ["REVOKED"])
        wait_for(lambda: self.a.credentials.pending() == [])
        self.assertIsNone(self.a.credentials.bearer(self.b.identity.device_id))
        self.assertIsNone(self.b.credentials.bearer(self.a.identity.device_id))
        self.assertIsNone(self.issued_hash(self.a, self.b.identity.device_id))
        self.assertIsNone(self.issued_hash(self.b, self.a.identity.device_id))
        self.assertNotIn(self.a.identity.dial_public, self.b.link_host.link.allowed)
        self.assertIn(self.a.identity.listen_public, self.b.link_host.link.closed_dials)
        self.assertFalse(self.a.state()["pairs"][0]["unpair_notice_pending"])

    def test_unpair_notice_waits_until_the_other_device_is_reachable(self):
        self.paired()
        b_link = self.network.links.pop(self.b.identity.listen_public)
        self.a.revoke(self.b.identity.device_id)
        time.sleep(0.5)
        self.assertEqual([item.device_id for item in self.a.credentials.pending()], [self.b.identity.device_id])
        self.assertTrue(self.a.state()["pairs"][0]["unpair_notice_pending"])
        self.assertEqual([pair.state for pair in self.pairs(self.b)], ["ACTIVE"])
        self.network.links[self.b.identity.listen_public] = b_link
        self.assertTrue(self.a.deliver_revocations())
        self.assertEqual([pair.state for pair in self.pairs(self.b)], ["REVOKED"])
        self.assertEqual(self.a.credentials.pending(), [])

    def test_unpair_notice_retries_after_sidecar_rejects_dial(self):
        self.paired()
        peer = self.pairs(self.a)[0]
        connection = open_database(self.a.data_dir / NODE_DATABASE_NAME, "node")
        try:
            revoke_pair(connection, peer.device_id, self.clock())
        finally:
            connection.close()
        self.a.credentials.revoke(peer.device_id, peer.listen_public_key, peer.derp_home_region)
        with patch.object(self.a.link_host.link, "dial", side_effect=LinkError("LINK_UNREACHABLE")):
            self.assertFalse(self.a.deliver_revocations())
        self.assertEqual(len(self.a.credentials.pending()), 1)
        self.assertTrue(self.a.deliver_revocations())
        self.assertEqual([pair.state for pair in self.pairs(self.b)], ["REVOKED"])

    def test_unpair_endpoint_needs_the_issued_token(self):
        self.paired()
        for headers, want in (({"Authorization": "Bearer " + "ab" * 32}, 404), ({}, 403),
                              ({"Authorization": "Bearer short"}, 403)):
            connection = http.client.HTTPConnection("127.0.0.1", self.b._server.port, timeout=5)
            connection.request("POST", "/v1/pair/revoke", body=b"", headers={"Content-Length": "0", **headers})
            response = connection.getresponse()
            response.read()
            connection.close()
            self.assertEqual(response.status, want)
        self.assertEqual([pair.state for pair in self.pairs(self.b)], ["ACTIVE"])

    def test_confirm_without_a_token_is_refused(self):
        self.exchange()
        session = self.a._current
        sid = session.sid
        for token in ("", "short"):
            request = {"session": sid, "decision": "CONFIRM", "token": token,
                       "mac": pairing._mac(session.secret, "decision", sid, "CONFIRM", token)}
            self.assertIsNone(self.a.peer_decision(request))
        self.assertEqual(self.session(self.a)["peer_decision"], "PENDING")

    def test_listener_starts_with_the_node_when_pairs_exist(self):
        self.paired()
        self.a.close()
        restarted = PairingManager(self.a.data_dir, self.channel, FakeLinkHost(self.network, self.a.identity),
                                   clock_ms=self.clock)
        self.addCleanup(restarted.close)
        restarted.start()
        wait_for(lambda: self.b.identity.dial_public in restarted.link_host.link.allowed)
        self.assertEqual(restarted.link_host.link.services, {PAIRING_PORT: restarted._server.port})
        lonely = self.node("C", 13)
        lonely.start()
        time.sleep(0.3)
        self.assertEqual(lonely.link_host.started, 0)


class PairedModeContractTests(unittest.TestCase):
    """The example /api/state for #124 follows the contract in spec/api/README.md (#123)."""

    EXAMPLE = Path(__file__).resolve().parents[1] / "spec" / "api" / "examples" / "node-state-paired.json"

    @unittest.skipUnless(EXAMPLE.is_file(), "spec/ is kept outside the installed wheel")
    def test_example_state_matches_the_contract(self):
        raw = self.EXAMPLE.read_text(encoding="utf-8")
        state = json.loads(raw)
        uuid = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
        self.assertEqual(set(state), {"mode", "device", "pairs", "offers", "jobs"})
        self.assertEqual(state["mode"], "paired")
        self.assertEqual(set(state["device"]), {"device_id", "identity_code", "display_name", "controller", "error",
                                                "rx_slots", "tx_slots", "rx_active", "tx_active", "links"})
        self.assertEqual(state["device"]["controller"], "local")
        for pair in state["pairs"]:
            self.assertEqual(set(pair), {"device_id", "display_name", "identity_code", "state", "online"})
            self.assertRegex(pair["device_id"], uuid)
            self.assertIn(pair["state"], ("ACTIVE", "REVOKED"))
        for offer in state["offers"]:
            self.assertEqual(set(offer), {"offer_id", "source_device_id", "source_name", "file_name", "size_bytes",
                                          "expires_at", "save_location", "reason", "state", "ui", "allow_forward",
                                          "can_act"})
        progress_fields = {"job_id", "total_bytes", "verified_bytes", "activity", "connection", "rechecking",
                           "receipt", "file_verified", "location", "eta", "outcome"}
        for job in state["jobs"]:
            self.assertTrue({"job_id", "role", "file_name", "state", "consent", "allow_forward", "error",
                             "progress"} <= set(job))
            self.assertEqual(set(job["progress"]), progress_fields)
            for target in job.get("targets", []):
                self.assertEqual(set(target), {"device_id", "device_name", "state", "relay", "progress"})
                self.assertEqual(set(target["progress"]), progress_fields)
        # No token, key or Croc code in the view.
        self.assertIsNone(re.search(r"[0-9a-f]{64}|nodekey:|privkey:", raw))

    FLOW_EXAMPLE = EXAMPLE.with_name("node-state-transfer-flow.json")

    @unittest.skipUnless(FLOW_EXAMPLE.is_file(), "spec/ is kept outside the installed wheel")
    def test_flow_fixture_shows_forwarding_and_recovery_without_measured_links(self):
        raw = self.FLOW_EXAMPLE.read_text(encoding="utf-8")
        state = json.loads(raw)
        job, = state["jobs"]
        flow = job["transfer_flow"]
        source, *targets = flow["nodes"]
        by_id = {node["device_id"]: node for node in targets}
        self.assertEqual(source["device_id"], state["device"]["device_id"])
        self.assertEqual(set(by_id), {target["device_id"] for target in job["targets"]})
        receive, forward = flow["assignments"]
        self.assertEqual(receive["state"], "RUNNING")
        self.assertEqual(forward["state"], "RUNNING")
        self.assertEqual(receive["from"], source["device_id"])
        self.assertEqual(receive["to"], forward["from"])
        self.assertIn(forward["batch_index"], by_id[forward["from"]]["held_batches"])
        self.assertIn(forward["batch_index"], by_id[forward["from"]]["forwarding_batches"])
        recovered = forward["to"]
        self.assertGreater(by_id[recovered]["verified_bytes"], 0)
        self.assertEqual([e["kind"] for e in flow["events"] if e["device_id"] == recovered],
                         ["INVENTORY_RECONCILED", "NODE_ONLINE", "NODE_OFFLINE"])
        for link in flow["links"]:
            self.assertIsNone(link["kind"])
            self.assertIsNone(link["measured_at"])
            self.assertIsNone(link["goodput_bps"])
        self.assertIsNone(re.search(r"[0-9a-f]{64}|nodekey:|privkey:", raw))


class NodeApiTests(Fixture):
    """The loopback UI API drives pairing with the usual session cookie and CSRF token."""

    def serve(self, pairing):
        import uvicorn
        from ratatoss.app import create_app

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(port, pairing=pairing), log_level="warning",
                                               access_log=False, ws="none", lifespan="on"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        wait_for(lambda: server.started)

        def stop():
            server.should_exit = True
            thread.join(timeout=10)
        self.addCleanup(stop)
        from test_node_agent import Browser
        return Browser(port).open()

    def test_pairing_through_the_ui_api(self):
        a, b = self.serve(self.a), self.serve(self.b)
        code = a.post("/api/device-pairing/open", {"display_name": "Máy A"})["session"]["code"]
        b.post("/api/device-pairing/join", {"code": code, "display_name": "Máy B"})
        for browser in (a, b):
            wait_for(lambda browser=browser: browser.request("GET", "/api/device-pairing")[1]["session"]["status"]
                     == "CONFIRM")
        for browser in (b, a):
            shown = browser.request("GET", "/api/device-pairing")[1]["session"]["id"]
            browser.post("/api/device-pairing/decision", {"session": shown, "decision": "CONFIRM"})
        status = wait_for(lambda: a.request("GET", "/api/device-pairing")[1]["pairs"])
        self.assertEqual(status[0]["state"], "ACTIVE")
        device = status[0]["device_id"]
        revoked = a.post(f"/api/device-pairs/{device}/revoke")
        self.assertEqual(revoked["pairs"][0]["state"], "REVOKED")
        a.post(f"/api/device-pairs/{device}/revoke", want=409)
        a.post("/api/device-pairs/not-a-uuid/revoke", want=400)

    def test_errors_csrf_and_unavailable_pairing(self):
        a = self.serve(self.a)
        status, body, _ = a.request("POST", "/api/device-pairing/open", {"display_name": "Máy A"}, csrf=False)
        self.assertEqual(status, 403)
        a.post("/api/device-pairing/open", {"display_name": "Máy A", "extra": 1}, want=400)
        error = a.post("/api/device-pairing/join", {"code": "nope", "display_name": "Máy A"}, want=400)["error"]
        self.assertEqual(error["code"], "PAIRING_INVALID_CODE")
        self.assertTrue(error["message"])
        a.post("/api/device-pairing/decision", {"session": "0" * 16, "decision": "CONFIRM"}, want=409)
        a.post("/api/device-pairing/decision", {"decision": "CONFIRM"}, want=400)

        missing = self.serve(None)
        status, body, _ = missing.request("GET", "/api/device-pairing")
        self.assertEqual((status, body["error"]["code"]), (503, "PAIRING_UNAVAILABLE"))


@unittest.skipIf(os.name == "nt", "the stand-in croc is a script; Windows needs an .exe")
class CrocCardChannelTests(unittest.TestCase):
    FAKE = """\
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("croc version " + os.environ.get("FAKE_VERSION", "11.6.5"))
    sys.exit(0)
with open(os.environ["FAKE_RECORD"], "a") as out:
    out.write(json.dumps({"argv": args, "secret": os.environ.get("CROC_SECRET"), "cwd": os.getcwd(),
                          "config": os.environ.get("CROC_CONFIG_DIR")}) + "\\n")
if os.environ.get("FAKE_FAIL"):
    sys.exit(1)
if "send" not in args:
    open("card.json", "wb").write(os.environ.get("FAKE_CARD", "{}").encode())
"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.croc = self.root / "croc"
        self.croc.write_text(f"#!{sys.executable}\n{self.FAKE}", encoding="utf-8")
        self.croc.chmod(self.croc.stat().st_mode | stat.S_IXUSR)
        self.record = self.root / "record.jsonl"
        self.env = {"FAKE_RECORD": str(self.record)}
        self.channel = self.make_channel()

    def make_channel(self, **env):
        return CrocCardChannel(self.croc, "relay.example:9009", work_root=self.root / "work",
                               expected_sha256=hashlib.sha256(self.croc.read_bytes()).hexdigest(),
                               extra_env={**self.env, **env})

    def records(self):
        return [json.loads(line) for line in self.record.read_text().splitlines()]

    def test_code_goes_in_the_environment_and_relay_is_explicit(self):
        self.channel.verify()
        cancel = threading.Event()
        self.channel.send(b'{"a":1}', "ABCD-EFGH-JKMN", time.monotonic() + 10, cancel)
        receiver = self.make_channel(FAKE_CARD='{"b":2}')
        self.assertEqual(receiver.receive("ABCD-EFGH-JKMN", time.monotonic() + 10, cancel), b'{"b":2}')
        send, receive = self.records()
        self.assertEqual(send["argv"], ["--disable-clipboard", "--no-update-check", "--relay", "relay.example:9009",
                                        "send", "--no-local", "--transport", "relay", "card.json"])
        self.assertEqual(receive["argv"], ["--disable-clipboard", "--no-update-check", "--relay",
                                           "relay.example:9009", "--yes"])
        for record in (send, receive):
            self.assertEqual(record["secret"], "ABCD-EFGH-JKMN")
            self.assertNotIn("ABCD-EFGH-JKMN", " ".join(record["argv"]))
            self.assertTrue(record["config"].startswith(record["cwd"]))
        self.assertEqual(list((self.root / "work").iterdir()), [])

    def test_failures_and_wrong_binaries_are_reported(self):
        with self.assertRaises(PairingError):
            self.make_channel(FAKE_FAIL="1").receive("ABCD-EFGH-JKMN", time.monotonic() + 10, threading.Event())
        with self.assertRaises(PairingError):
            CrocCardChannel(self.croc, work_root=self.root, expected_sha256="0" * 64).verify()
        os.environ["FAKE_VERSION"] = "10.0.0"
        self.addCleanup(os.environ.pop, "FAKE_VERSION", None)
        with self.assertRaises(PairingError):
            self.channel.verify()


if __name__ == "__main__":
    unittest.main()
