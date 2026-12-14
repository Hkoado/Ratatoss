"""Measure publish_delivery read bytes and duration on a temp fixture.

Usage: python -B scripts/measure_assembly_io.py [runs]
Random data in a temporary directory only; nothing is written elsewhere.
Same fixture and cache policy each run: files are freshly written and the OS
page cache is NOT dropped (warm cache), so duration is a relative indicator.
"""

import json
from pathlib import Path
import os
import shutil
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_assembly_io as fixture  # noqa: E402

fixture.PIECE, fixture.BATCH, fixture.SIZE = 256 * 1024, 4 * 1024 ** 2, 32 * 1024 ** 2 + 12345


def once():
    root = Path(tempfile.mkdtemp(prefix="ratatoss-assembly-measure-"))
    try:
        data = os.urandom(fixture.SIZE)
        store, job_id, manifest, output = fixture.make_job(root, data)
        with store:
            counter = [0]
            with fixture.count_reads(counter):
                started = time.perf_counter()
                store.publish_delivery(job_id)
                elapsed = time.perf_counter() - started
        assert output.read_bytes() == data
        return counter[0], elapsed
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    results = [once() for _ in range(runs)]
    durations = sorted(r[1] for r in results)
    print(json.dumps({
        "file_bytes": fixture.SIZE, "runs": runs,
        "read_bytes": sorted({r[0] for r in results}),
        "read_ratio": results[0][0] / fixture.SIZE,
        "duration_s_median": durations[len(durations) // 2],
        "duration_s_all": [round(d, 4) for d in durations],
    }))


if __name__ == "__main__":
    main()
