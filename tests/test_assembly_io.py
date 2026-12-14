"""Read-I/O budget for NodeStore.publish_delivery (temporary files only)."""

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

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
        self.root = Path(tempfile.mkdtemp(prefix="ratatoss-assembly-io-"))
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

    def test_corrupt_batch_is_rejected_invalidated_and_not_published(self):
        store, job_id, manifest, output = make_job(self.root, self.data)
        with store:
            path = store._batch_path(job_id, 1)
            raw = bytearray(path.read_bytes())
            raw[PIECE + 5] ^= 1  # same size, wrong piece/batch hash
            path.write_bytes(bytes(raw))
            with self.assertRaises(StoreError) as caught:
                store.publish_delivery(job_id)
            self.assertEqual(str(caught.exception), "BATCH_NOT_AVAILABLE")
            self.assertFalse(output.exists())
            self.assertNotIn(1, store.inventory(job_id))


if __name__ == "__main__":
    unittest.main()
