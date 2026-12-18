"""Recovery of cache files stranded in a retirement quarantine, and POSIX rollback of a failed removal.

Tests that exercise only the scan run on every platform whose removal is supported. Tests that call
the POSIX removal path (`os.name != "nt"`) run on the Linux/macOS CI jobs and were not run locally on
this Windows machine.
"""

import errno
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from ratatoss import _cache_files, cache_cleanup
from ratatoss._cache_files import removal_supported
from ratatoss.store import NodeStore

POSIX = os.name != "nt"


def scan(store, *, remove, retention=None, busy=()):
    return cache_cleanup.scan_cache(store, retention, set(busy), remove=remove, grace_ms=0)


@unittest.skipUnless(removal_supported(), "Requires identity-checked cache file removal")
class QuarantineRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.store = self.enterContext(NodeStore(self.directory / "node"))
        self.fixture = self.directory / "fixture.bin"
        self.payload = b"synthetic cache bytes"
        self.fixture.write_bytes(self.payload)
        self.size = len(self.payload)

    def source(self, *, close=True):
        job_id = str(uuid4())
        self.store.import_source(job_id, str(uuid4()), self.fixture, max_bytes=1024)
        if close:
            self.store.close_job(job_id)
        return job_id, self.store.jobs / job_id / "source.bin"

    def strand(self, cache, name="source.bin"):
        """Leave the file where a crash between the rename and the unlink would leave it."""
        quarantine = cache.parent / f".cache-retire-{uuid4().hex}"
        quarantine.mkdir(mode=0o700)
        stranded = quarantine / name
        cache.rename(stranded)
        return quarantine, stranded

    def test_stranded_cache_is_counted_and_removed_once_after_restart(self):
        _, cache = self.source()
        quarantine, stranded = self.strand(cache)
        self.assertEqual(scan(self.store, remove=False), (self.size, self.size, 0))
        self.assertEqual(scan(self.store, remove=True), (self.size, self.size, self.size))
        self.assertFalse(stranded.exists())
        self.assertFalse(quarantine.exists())
        self.assertEqual(scan(self.store, remove=True), (0, 0, 0))

    def test_stranded_cache_of_open_job_is_kept(self):
        _, cache = self.source(close=False)
        quarantine, stranded = self.strand(cache)
        self.assertEqual(scan(self.store, remove=True), (0, 0, 0))
        self.assertEqual(stranded.read_bytes(), self.payload)

    def test_stranded_cache_of_busy_job_is_kept(self):
        job_id, cache = self.source()
        _, stranded = self.strand(cache)
        self.assertEqual(scan(self.store, remove=False, busy=(job_id,)), (self.size, 0, 0))
        self.assertEqual(stranded.read_bytes(), self.payload)

    def test_stranded_hardlink_to_a_delivered_file_is_kept(self):
        job_id, cache = self.source()
        delivered = self.directory / "delivered.bin"
        os.link(cache, delivered)
        _, stranded = self.strand(cache)
        self.assertEqual(scan(self.store, remove=True), (0, 0, 0))
        self.assertEqual(stranded.read_bytes(), self.payload)
        self.assertEqual(delivered.read_bytes(), self.payload)

    def test_entry_with_an_unknown_name_is_never_removed(self):
        _, cache = self.source()
        quarantine, stranded = self.strand(cache, name="payload")
        self.assertEqual(scan(self.store, remove=True), (0, 0, 0))
        self.assertEqual(stranded.read_bytes(), self.payload)
        self.assertTrue(quarantine.is_dir())

    def test_empty_quarantine_directory_is_removed_and_foreign_directories_are_not(self):
        job_id, cache = self.source()
        empty = cache.parent / f".cache-retire-{uuid4().hex}"
        empty.mkdir()
        foreign = cache.parent / "not-a-quarantine"
        foreign.mkdir()
        self.assertEqual(scan(self.store, remove=True), (self.size, self.size, self.size))
        self.assertFalse(empty.exists())
        self.assertTrue(foreign.is_dir())

    def test_symlinked_quarantine_is_not_followed(self):
        _, cache = self.source()
        outside = self.directory / "outside"
        outside.mkdir()
        (outside / "source.bin").write_bytes(self.payload)
        link = cache.parent / f".cache-retire-{uuid4().hex}"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("The local account cannot create a symbolic link")
        scan(self.store, remove=True)
        self.assertEqual((outside / "source.bin").read_bytes(), self.payload)
        self.assertTrue(link.is_symlink())

    def test_stranded_staging_part_is_recovered_without_touching_user_files(self):
        _, cache = self.source()
        job = cache.parent
        orphan = job / f"tx-{uuid4().hex}.part"
        orphan.write_bytes(b"half")
        foreign = job / f"tx-{uuid4().hex}.part"
        os.link(self.fixture, foreign)
        _, stranded = self.strand(orphan, name=orphan.name)
        _, foreign_stranded = self.strand(foreign, name=foreign.name)
        self.assertEqual(scan(self.store, remove=True), (self.size + 4, self.size + 4, self.size + 4))
        self.assertFalse(stranded.exists())
        self.assertTrue(foreign_stranded.is_file())
        self.assertEqual(self.fixture.read_bytes(), self.payload)

    def test_stranded_link_to_a_batch_frees_the_batch_too(self):
        _, cache = self.source()
        part = cache.parent / f"tx-{uuid4().hex}.part"
        os.link(cache, part)
        _, stranded = self.strand(part, name=part.name)
        self.assertEqual(os.lstat(cache).st_nlink, 2)
        self.assertEqual(scan(self.store, remove=True), (self.size, self.size, self.size))
        self.assertFalse(stranded.exists() or cache.exists())

    def test_same_inode_with_other_size_or_mtime_is_not_the_expected_file(self):
        target = self.directory / "identity.bin"
        target.write_bytes(b"first")
        expected = os.lstat(target)
        self.assertTrue(_cache_files._same_private_file(os.lstat(target), expected))
        target.write_bytes(b"much longer replacement")
        self.assertEqual(os.lstat(target).st_ino, expected.st_ino)
        self.assertFalse(_cache_files._same_private_file(os.lstat(target), expected))
        target.write_bytes(b"first")
        os.utime(target, ns=(expected.st_atime_ns, expected.st_mtime_ns + 5_000_000_000))
        self.assertFalse(_cache_files._same_private_file(os.lstat(target), expected))

    def test_busy_job_keeps_a_stranded_file_even_when_removing(self):
        job_id, cache = self.source()
        _, stranded = self.strand(cache)
        self.assertEqual(scan(self.store, remove=True, busy=(job_id,)), (0, 0, 0))
        self.assertEqual(stranded.read_bytes(), self.payload)

    def test_repeated_and_concurrent_cleanup_never_count_a_file_twice(self):
        files = [self.source()[1] for _ in range(8)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: scan(self.store, remove=True), range(8)))
        self.assertEqual(sum(removed for *_, removed in results), self.size * len(files))
        self.assertFalse(any(path.exists() for path in files))
        self.assertEqual(scan(self.store, remove=True), (0, 0, 0))


@unittest.skipUnless(POSIX and removal_supported(), "POSIX directory-descriptor removal path")
class PosixRemovalRollbackTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.job = self.directory / "job"
        self.job.mkdir()
        self.cache = self.job / "source.bin"
        self.payload = b"synthetic cache bytes"
        self.cache.write_bytes(self.payload)

    def quarantines(self):
        return sorted(self.job.glob(".cache-retire-*"))

    def test_failed_unlink_leaves_one_name_not_a_second_hardlink(self):
        expected = os.lstat(self.cache)
        real_unlink = os.unlink

        def deny(path, *args, **kwargs):
            if kwargs.get("dir_fd") is not None:
                raise OSError(errno.EBUSY, "synthetic busy")
            return real_unlink(path, *args, **kwargs)

        with patch.object(_cache_files.os, "unlink", deny):
            with self.assertRaises(OSError):
                _cache_files.remove_cache_file(self.cache, expected)
        remaining = [p for p in self.job.rglob("*") if p.is_file()]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(os.lstat(remaining[0]).st_nlink, 1)
        self.assertEqual(remaining[0].read_bytes(), self.payload)

    def test_crash_between_rename_and_unlink_is_recovered_by_a_later_scan(self):
        store = self.enterContext(NodeStore(self.directory / "node"))
        job_id = str(uuid4())
        fixture = self.directory / "fixture.bin"
        fixture.write_bytes(self.payload)
        store.import_source(job_id, str(uuid4()), fixture, max_bytes=1024)
        store.close_job(job_id)
        source = store.jobs / job_id / "source.bin"

        class Crash(BaseException):
            pass

        def crash(*_args, **_kwargs):
            raise Crash()

        with patch.object(_cache_files.os, "unlink", crash):
            with self.assertRaises(Crash):
                _cache_files.remove_cache_file(source, os.lstat(source))
        self.assertFalse(source.exists())
        self.assertEqual(len(list(source.parent.glob(".cache-retire-*"))), 1)
        size = len(self.payload)
        self.assertEqual(scan(store, remove=True), (size, size, size))
        self.assertEqual(list(source.parent.glob(".cache-retire-*")), [])

    def test_replaced_regular_file_is_restored_to_its_name(self):
        expected = os.lstat(self.cache)
        self.cache.rename(self.directory / "old-inode.bin")
        self.cache.write_bytes(b"user data")
        real_stat = os.stat
        calls = []

        def stale_first_stat(path, *args, **kwargs):
            if not calls and path == "source.bin":
                calls.append(path)
                return expected
            return real_stat(path, *args, **kwargs)

        with patch.object(_cache_files.os, "stat", stale_first_stat):
            self.assertEqual(_cache_files.remove_cache_file(self.cache, expected), 0)
        self.assertEqual(self.cache.read_bytes(), b"user data")
        self.assertEqual(self.quarantines(), [])

    def test_directory_swapped_in_before_the_move_is_restored_in_place(self):
        expected = os.lstat(self.cache)
        self.cache.unlink()
        self.cache.mkdir()
        (self.cache / "user.txt").write_bytes(b"user data")
        real_stat = os.stat
        calls = []

        def stale_first_stat(path, *args, **kwargs):
            if not calls and path == "source.bin":
                calls.append(path)
                return expected
            return real_stat(path, *args, **kwargs)

        with patch.object(_cache_files.os, "stat", stale_first_stat):
            self.assertEqual(_cache_files.remove_cache_file(self.cache, expected), 0)
        self.assertTrue(stat.S_ISDIR(os.lstat(self.cache).st_mode))
        self.assertEqual((self.cache / "user.txt").read_bytes(), b"user data")
        self.assertEqual(self.quarantines(), [])

    def test_replacement_that_cannot_be_restored_stays_quarantined_and_untouched(self):
        expected = os.lstat(self.cache)
        # Keep the old inode alive so the new file cannot be handed the same inode number.
        self.cache.rename(self.directory / "old-inode.bin")
        self.cache.write_bytes(b"user data")
        real_stat, real_rename = os.stat, os.rename
        calls = []

        def stale_first_stat(path, *args, **kwargs):
            if not calls and path == "source.bin":
                calls.append(path)
                return expected
            return real_stat(path, *args, **kwargs)

        def rename_then_recreate(src, dst, *args, **kwargs):
            real_rename(src, dst, *args, **kwargs)
            if src == "source.bin":
                self.cache.write_bytes(b"newer user data")

        with patch.object(_cache_files.os, "stat", stale_first_stat), \
                patch.object(_cache_files.os, "rename", rename_then_recreate):
            self.assertEqual(_cache_files.remove_cache_file(self.cache, expected), 0)
        self.assertEqual(self.cache.read_bytes(), b"newer user data")
        held = [p for p in self.job.rglob("*") if p.is_file() and p != self.cache]
        self.assertEqual([p.read_bytes() for p in held], [b"user data"])
        # Recovery only ever removes entries under a name the job owns, never this one.
        self.assertNotEqual(held[0].name, "source.bin")


if __name__ == "__main__":
    unittest.main()
