"""Read-I/O budget for NodeStore.publish_delivery (temporary files only)."""

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from ratatoss.batch_assembly import BatchInputError
from ratatoss.manifest import build_manifest
from ratatoss.store import NodeStore, StoreError

PIECE, BATCH, SIZE = 64 * 1024, 256 * 1024, 1024 * 1024 + 12345


class _Counting:
    def __init__(self, stream, counter):
        self._s, self._c = stream, counter

    def read(self, *args):
        data = self._s.read(*args)
        self._c[0] += len(data)
        return data

    def __enter__(self):
        self._s.__enter__()
        return self

    def __exit__(self, *exc):
        return self._s.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._s, name)


@contextmanager
def count_reads(counter):
    """Count bytes returned by binary-read Path.open() calls."""
    original = Path.open

    def opened(path, mode="r", *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        return _Counting(stream, counter) if mode == "rb" else stream

    with patch.object(Path, "open", opened):
        yield


def make_job(root, data):
    """Return (store, job_id, manifest, output) with every batch received."""
    source = root / "sample.bin"
    source.write_bytes(data)
    manifest = build_manifest(source, piece_size=PIECE, batch_size=BATCH)
    output = root / "delivered.bin"
    store = NodeStore(root / "node")
    job_id = str(uuid4())
    store.register_target(job_id, str(uuid4()), str(uuid4()), manifest, output,
                          consent_request_key=str(uuid4()), allow_forward=True)
    for batch in manifest.batches:
        assignment = str(uuid4())
        store.begin_receive(job_id, batch.index, assignment).write_bytes(
            data[batch.offset:batch.offset + batch.size])
        store.commit_receive(assignment)
    return store, job_id, manifest, output


class AssemblyIoTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ratatoss-assembly-io-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.data = os.urandom(SIZE)

    def test_publish_reads_each_batch_byte_at_most_twice(self):
        store, job_id, manifest, output = make_job(self.root, self.data)
        with store:
            counter = [0]
            with count_reads(counter):
                store.publish_delivery(job_id)
        self.assertEqual(output.read_bytes(), self.data)
        # one pass over batches (piece+batch+full hashing) + one readback of the output
        self.assertLessEqual(counter[0], 2 * SIZE)

    def _leftovers(self, store, job_id):
        stage = store._delivery_stage(job_id)
        return [] if stage is None or not stage.exists() else sorted(
            p.name for p in stage.iterdir() if p.name.startswith("ratatoss-assemble-"))

    def test_corrupt_batch_is_rejected_invalidated_and_not_published(self):
        # Contract of tests.test_store (original): the BatchInputError (a ValueError)
        # carrying the batch digest message propagates; batch is revoked, no receipt.
        store, job_id, manifest, output = make_job(self.root, self.data)
        with store:
            path = store._batch_path(job_id, 1)
            raw = bytearray(path.read_bytes())
            raw[PIECE + 5] ^= 1  # same size, wrong piece/batch hash
            path.write_bytes(bytes(raw))
            with self.assertRaisesRegex(ValueError, "Batch SHA-256 digest mismatch at index 1"):
                store.publish_delivery(job_id)
            self.assertFalse(output.exists())
            self.assertNotIn(1, store.inventory(job_id))
            self.assertIn(0, store.inventory(job_id))
            self.assertEqual(self._leftovers(store, job_id), [])
            kinds = [e["event_kind"] for e in store.pending_events(job_id)]
            self.assertNotIn("RECEIPT", kinds)

    def test_missing_resized_and_locked_batches_are_invalidated_without_publish(self):
        for name in ("missing", "resized", "locked"):
            with self.subTest(name):
                root = self.root / name
                root.mkdir()
                store, job_id, manifest, output = make_job(root, self.data)
                with store:
                    path = store._batch_path(job_id, 2)
                    if name == "missing":
                        path.unlink()
                    elif name == "resized":
                        path.write_bytes(path.read_bytes()[:-1])
                    if name == "locked":
                        real_open = Path.open

                        def locked(p, mode="r", *a, **k):
                            if p == path and mode == "rb":
                                raise PermissionError(13, "sharing violation")
                            return real_open(p, mode, *a, **k)

                        with patch.object(Path, "open", locked):
                            with self.assertRaises(BatchInputError):
                                store.publish_delivery(job_id)
                    else:
                        with self.assertRaises(StoreError) as caught:
                            store.publish_delivery(job_id)
                        self.assertEqual(str(caught.exception), "BATCH_NOT_AVAILABLE")
                    self.assertFalse(output.exists())
                    self.assertNotIn(2, store.inventory(job_id))
                    self.assertEqual(self._leftovers(store, job_id), [])

    def test_enospc_mid_assembly_keeps_inventory_and_publishes_nothing(self):
        store, job_id, manifest, output = make_job(self.root, self.data)
        with store:
            real_fsync = os.fsync
            state = {"armed": True}

            def full_disk(fd):
                if state["armed"]:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_fsync(fd)

            import ratatoss.store as store_module
            real_assemble = store_module.assemble_batches

            def assemble_on_full_disk(*args, **kwargs):
                with patch("os.fsync", full_disk):  # only the assembly's own fsync
                    return real_assemble(*args, **kwargs)

            with patch.object(store_module, "assemble_batches", assemble_on_full_disk):
                with self.assertRaises(StoreError) as caught:
                    store.publish_delivery(job_id)
            self.assertEqual(str(caught.exception), "NO_SPACE")
            self.assertEqual(caught.exception.__cause__.errno, errno.ENOSPC)
            self.assertFalse(output.exists())
            self.assertEqual(store.inventory(job_id), tuple(range(len(manifest.batches))))
            self.assertEqual(self._leftovers(store, job_id), [])
            state["armed"] = False
            self.assertEqual(store.publish_delivery(job_id).read_bytes(), self.data)

    def test_no_overwrite_of_existing_destination(self):
        store, job_id, manifest, output = make_job(self.root, self.data)
        with store:
            output.write_bytes(b"user file")
            with self.assertRaises(StoreError) as caught:
                store.publish_delivery(job_id)
            self.assertEqual(str(caught.exception), "PATH_CONFLICT")
            self.assertEqual(output.read_bytes(), b"user file")


if __name__ == "__main__":
    unittest.main()
