import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from ratatoss.database import NODE_DATABASE_NAME, open_database
from ratatoss.identity import DeviceIdentity, load_or_create_identity
from ratatoss.pair_store import (
    PairStoreError,
    PeerCard,
    activate_pair,
    active_public_keys,
    get_pair,
    list_pairs,
    pair_for_token,
    revoke_pair,
)


def card_for(identity: DeviceIdentity, name="Máy B", region=7) -> PeerCard:
    return PeerCard(name, identity.listen_public, identity.dial_public, region)


class PairStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.own = load_or_create_identity(root / "a")
        self.peer = load_or_create_identity(root / "b")
        self.other = load_or_create_identity(root / "c")
        self.db = self.enterContext(closing(open_database(root / "a" / NODE_DATABASE_NAME, "node")))

    def assertCode(self, code, operation):
        with self.assertRaises(PairStoreError) as raised:
            operation()
        self.assertEqual(raised.exception.code, code)

    def test_active_pair_pins_peer_keys_and_region(self):
        pair = activate_pair(self.db, self.own, card_for(self.peer, "  Máy B  "), 100)
        self.assertEqual(pair.device_id, self.peer.device_id)
        self.assertEqual(pair.display_name, "Máy B")
        self.assertEqual((pair.listen_public_key, pair.dial_public_key, pair.derp_home_region),
                         (self.peer.listen_public, self.peer.dial_public, 7))
        self.assertEqual((pair.state, pair.paired_at_ms, pair.revoked_at_ms), ("ACTIVE", 100, None))
        self.assertEqual(list_pairs(self.db), [pair])
        self.assertEqual(active_public_keys(self.db), {self.peer.listen_public, self.peer.dial_public})

    def test_rejects_self_pair_and_second_active_pair(self):
        self.assertCode("SELF_PAIR", lambda: activate_pair(self.db, self.own, card_for(self.own), 1))
        mixed = PeerCard("Lai", self.peer.listen_public, self.own.dial_public, 7)
        self.assertCode("SELF_PAIR", lambda: activate_pair(self.db, self.own, mixed, 1))
        activate_pair(self.db, self.own, card_for(self.peer), 1)
        self.assertCode("ALREADY_PAIRED", lambda: activate_pair(self.db, self.own, card_for(self.peer), 2))
        self.assertEqual(get_pair(self.db, self.peer.device_id).paired_at_ms, 1)

    def test_revoke_then_pair_again_on_the_same_row(self):
        activate_pair(self.db, self.own, card_for(self.peer), 10)
        revoked = revoke_pair(self.db, self.peer.device_id, 20)
        self.assertEqual((revoked.state, revoked.revoked_at_ms), ("REVOKED", 20))
        self.assertEqual(active_public_keys(self.db), frozenset())
        self.assertCode("NOT_ACTIVE", lambda: revoke_pair(self.db, self.peer.device_id, 21))
        self.assertCode("NOT_FOUND", lambda: revoke_pair(self.db, self.other.device_id, 21))

        again = activate_pair(self.db, self.own, card_for(self.peer, "Máy B mới", 9), 30)
        self.assertEqual((again.state, again.display_name, again.derp_home_region, again.revoked_at_ms),
                         ("ACTIVE", "Máy B mới", 9, None))
        self.assertEqual(len(list_pairs(self.db)), 1)

    def test_key_already_pinned_for_another_device_is_rejected(self):
        activate_pair(self.db, self.own, card_for(self.peer), 1)
        reused = PeerCard("Máy C", self.other.listen_public, self.peer.dial_public, 7)
        self.assertCode("KEY_CONFLICT", lambda: activate_pair(self.db, self.own, reused, 2))
        self.assertIsNone(get_pair(self.db, self.other.device_id))

    def test_key_pinned_in_the_other_role_for_another_device_is_rejected(self):
        activate_pair(self.db, self.own, card_for(self.peer), 1)
        # C's dialing key equals B's listening key.
        dial_reuses_listen = PeerCard("Máy C", self.other.listen_public, self.peer.listen_public, 7)
        self.assertCode("KEY_CONFLICT", lambda: activate_pair(self.db, self.own, dial_reuses_listen, 2))
        # D's listening key equals B's dialing key.
        listen_reuses_dial = PeerCard("Máy D", self.peer.dial_public, self.other.dial_public, 7)
        self.assertCode("KEY_CONFLICT", lambda: activate_pair(self.db, self.own, listen_reuses_dial, 2))
        self.assertEqual([pair.device_id for pair in list_pairs(self.db)], [self.peer.device_id])
        self.assertEqual(active_public_keys(self.db), {self.peer.listen_public, self.peer.dial_public})

    def test_revoked_pair_still_reserves_its_keys(self):
        activate_pair(self.db, self.own, card_for(self.peer), 1)
        revoke_pair(self.db, self.peer.device_id, 2)
        reused = PeerCard("Máy C", self.other.listen_public, self.peer.listen_public, 7)
        self.assertCode("KEY_CONFLICT", lambda: activate_pair(self.db, self.own, reused, 3))

    def test_invalid_cards_are_rejected_before_writing(self):
        valid = card_for(self.peer)
        for card in (
            PeerCard("", valid.listen_public_key, valid.dial_public_key, 7),
            PeerCard("x" * 65, valid.listen_public_key, valid.dial_public_key, 7),
            PeerCard("Máy\nB", valid.listen_public_key, valid.dial_public_key, 7),
            PeerCard("Máy B", valid.listen_public_key, valid.listen_public_key, 7),
            PeerCard("Máy B", valid.listen_public_key.upper(), valid.dial_public_key, 7),
            PeerCard("Máy B", self.peer.listen_private, valid.dial_public_key, 7),
            PeerCard("Máy B", valid.listen_public_key, valid.dial_public_key, 0),
            PeerCard("Máy B", valid.listen_public_key, valid.dial_public_key, True),
        ):
            with self.subTest(card=card):
                self.assertCode("INVALID_CARD", lambda: activate_pair(self.db, self.own, card, 1))
        self.assertEqual(list_pairs(self.db), [])


class NodeSchemaMigrationTests(unittest.TestCase):
    def test_schema_two_gains_the_pair_table_from_the_canonical_ddl(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fresh, old = root / "fresh.sqlite3", root / "old.sqlite3"
        with closing(open_database(fresh, "node")) as db:
            expected = db.execute("SELECT sql FROM sqlite_schema WHERE name = 'pairs'").fetchone()
        with closing(open_database(old, "node")) as db, db:
            db.execute("ALTER TABLE local_jobs DROP COLUMN advance_relay")
            db.execute("DROP TABLE pair_tokens")
            db.execute("DROP TABLE pairs")
            db.execute("PRAGMA user_version = 2")
        with closing(open_database(old, "node")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertEqual(db.execute("SELECT sql FROM sqlite_schema WHERE name = 'pairs'").fetchone(), expected)
        with closing(sqlite3.connect(old)) as db:
            db.execute("PRAGMA user_version = 6")
            db.commit()
        with self.assertRaisesRegex(ValueError, "Unsupported node database schema version"):
            open_database(old, "node")

    def test_schema_three_gains_the_pair_token_table_and_keeps_pairs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fresh, old = root / "fresh.sqlite3", root / "old.sqlite3"
        with closing(open_database(fresh, "node")) as db:
            expected = db.execute("SELECT sql FROM sqlite_schema WHERE name = 'pair_tokens'").fetchone()
        own = load_or_create_identity(root / "a")
        peer = card_for(load_or_create_identity(root / "b"), region=3)
        with closing(open_database(old, "node")) as db:
            activate_pair(db, own, peer, 5)
            with db:
                db.execute("ALTER TABLE local_jobs DROP COLUMN advance_relay")
                db.execute("DROP TABLE pair_tokens")
                db.execute("PRAGMA user_version = 3")
        with closing(open_database(old, "node")) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (5,))
            self.assertEqual(db.execute("SELECT sql FROM sqlite_schema WHERE name = 'pair_tokens'").fetchone(),
                             expected)
            self.assertEqual([pair.state for pair in list_pairs(db)], ["ACTIVE"])
            token = bytes(range(32))
            revoke_pair(db, peer.device_id, 7)
            activate_pair(db, own, peer, 8, token)
            self.assertEqual(pair_for_token(db, token).device_id, peer.device_id)
            revoke_pair(db, peer.device_id, 9)
            self.assertIsNone(pair_for_token(db, token))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pair_tokens").fetchone(), (0,))


if __name__ == "__main__":
    unittest.main()
