import json
import os
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile
import shutil

from ratatoss.node_config import NodeConfig
from ratatoss.transport import Batch, CrocError

root = Path(os.environ["RUNNER_TEMP"]).resolve()
with ZipFile(root / "upstream.zip") as archive, archive.open("croc.exe") as src:
    with (root / "upstream.exe").open("wb") as dst:
        shutil.copyfileobj(src, dst)
upstream = root / "upstream.exe"
patched = root / "patched/windows-amd64/croc.exe"
budget = 'endpoint = "localhost:9009"\ntransport = "derp"\nmin_goodput_bps = 8000000\nsetup_ms = 20\nverify_commit_ms = 2\nmargin_ms = 5\nadapter_timeout_ms = 1000\n'
config = root / "mixed.toml"

def adapters(standard, direct):
    config.write_text('[controller]\nurl = "https://controller.lab"\n[croc]\n'
                      f'executable = {json.dumps(str(standard))}\ndirect_only_executable = {json.dumps(str(direct))}\n'
                      f'[links.direct]\n{budget}direct_only = true\n[links.relay]\n{budget}', encoding="utf-8")
    return NodeConfig.load(config).croc_adapters(root / "mixed-work")

factory = adapters(upstream, patched)
batch = Batch(uuid4(), 1, "a" * 64)
for name, binary in (("direct", patched), ("relay", upstream)):
    adapter = factory(name)
    assert adapter.executable == binary
    assert all(("--direct-only" in adapter.argv(role, batch)) == (name == "direct") for role in ("rx", "tx"))
    print(name, "passed signature-independent SHA-256, version and CLI flag checks on Windows")
factory = adapters(patched, upstream)
for name in ("relay", "direct"):
    try:
        factory(name)
    except CrocError as exc:
        assert exc.code == "CROC_DIGEST_MISMATCH"
        print(name, "rejected the swapped executable")
    else:
        raise AssertionError(name)
