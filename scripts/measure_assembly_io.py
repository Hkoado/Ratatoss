"""Measure application read bytes and duration of NodeStore.publish_delivery.

Usage:
  python -B scripts/measure_assembly_io.py --tree <repo root> [--label NAME]
         [--runs N] [--size-mib M] [--piece-kib K] [--batch-mib B] [--out FILE]

--tree selects which checkout's `ratatoss` package is measured, so the same
script and the same synthetic fixture run against the baseline (commit
2832414) and against this tree. Data is random bytes in a temporary
directory; nothing else is written. Bytes are counted at Path.open("rb")
streams (application reads); OS page cache is NOT dropped, so durations are
WARM-cache indicators only (files are freshly written by the same process).
Raw per-run values are printed; no speedup is computed here.
"""

import argparse
import json
import os
from contextlib import contextmanager
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch
from uuid import uuid4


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
    original = Path.open

    def opened(path, mode="r", *args, **kwargs):
        stream = original(path, mode, *args, **kwargs)
        return _Counting(stream, counter) if mode == "rb" else stream

    with patch.object(Path, "open", opened):
        yield


def once(args):
    from ratatoss.manifest import build_manifest
    from ratatoss.store import NodeStore
    root = Path(tempfile.mkdtemp(prefix="ratatoss-assembly-measure-"))
    try:
        size = args.size_mib * 1024 ** 2 + 12345
        data = os.urandom(size)
        source = root / "sample.bin"
        source.write_bytes(data)
        manifest = build_manifest(source, piece_size=args.piece_kib * 1024,
                                  batch_size=args.batch_mib * 1024 ** 2)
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
        with store:
            counter = [0]
            with count_reads(counter):
                started = time.perf_counter()
                store.publish_delivery(job_id)
                elapsed = time.perf_counter() - started
        assert output.read_bytes() == data
        return size, counter[0], elapsed
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tree", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--label", default="")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--size-mib", type=int, default=32)
    parser.add_argument("--piece-kib", type=int, default=256)
    parser.add_argument("--batch-mib", type=int, default=4)
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    tree = Path(args.tree).resolve()
    sys.path.insert(0, str(tree))
    import ratatoss
    assert Path(ratatoss.__file__).resolve().is_relative_to(tree), ratatoss.__file__
    results = [once(args) for _ in range(args.runs)]
    report = {
        "label": args.label, "tree": str(tree), "cache": "warm (OS page cache not dropped)",
        "file_bytes": results[0][0], "piece_bytes": args.piece_kib * 1024,
        "batch_bytes": args.batch_mib * 1024 ** 2, "runs": args.runs,
        "read_bytes_per_run": [r[1] for r in results],
        "read_ratio_per_run": [round(r[1] / r[0], 4) for r in results],
        "duration_s_per_run": [round(r[2], 4) for r in results],
    }
    text = json.dumps(report)
    print(text)
    if args.out:
        with open(args.out, "a", encoding="utf-8") as stream:
            stream.write(text + "\n")


if __name__ == "__main__":
    main()
