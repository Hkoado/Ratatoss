"""WinError 32 on pair-credentials.part: concurrent writers and short-lived foreign handles."""

import shutil
import threading
import time
import unittest
from pathlib import Path
from uuid import uuid4

from ratatoss.pair_credentials import PairCredentials


def device_id() -> str:
    return str(uuid4())


class PairCredentialsConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / f".tmp-pair-credentials-{uuid4().hex}"
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_two_instances_on_one_directory_do_not_lose_updates_or_fail(self):
        stores = [PairCredentials(self.root) for _ in range(4)]
        devices = [device_id() for _ in range(40)]
        errors = []

        def work(index):
            try:
                for device in devices[index::4]:
                    stores[index].store(device, "a" * 64)
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(repr(exc))

        threads = [threading.Thread(target=work, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        fresh = PairCredentials(self.root)
        self.assertEqual([fresh.bearer(device) for device in devices], ["a" * 64] * 40)

    def test_short_foreign_handle_on_part_file_is_retried(self):
        credentials = PairCredentials(self.root)
        part = credentials.path.with_suffix(".part")
        part.write_bytes(b"")
        held, release = threading.Event(), threading.Event()

        def hold():
            with part.open("rb"):
                held.set()
                release.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))
        threading.Timer(0.3, release.set).start()
        started = time.monotonic()
        device = device_id()
        try:
            credentials.store(device, "b" * 64)
        finally:
            release.set()
            holder.join(5)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(PairCredentials(self.root).bearer(device), "b" * 64)

    def test_reader_holding_credentials_file_does_not_break_replace(self):
        credentials = PairCredentials(self.root)
        first = device_id()
        credentials.store(first, "c" * 64)
        held, release = threading.Event(), threading.Event()

        def hold():
            with credentials.path.open("rb"):
                held.set()
                release.wait(5)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))
        threading.Timer(0.3, release.set).start()
        second = device_id()
        try:
            credentials.store(second, "d" * 64)
        finally:
            release.set()
            holder.join(5)
        fresh = PairCredentials(self.root)
        self.assertEqual((fresh.bearer(first), fresh.bearer(second)), ("c" * 64, "d" * 64))


if __name__ == "__main__":
    unittest.main()
