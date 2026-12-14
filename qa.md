# Q01 local QA preparation (2026-12-14)

Host: Windows 11 single host. No build was run. No source, docs or plan changes. No pushes.

## Results

| Step | Status |
|---|---|
| `unittest discover -s packaging/windows -p test_launcher.py` (issue-9-win-build-env python) | OK: 18 tests, 2 skipped |
| `gh run download 46904869957 -n croc-direct-binaries -D build/pinned-inputs` | OK |
| SHA256 check (`.venv` python, `-I`) | all pinned hashes match (below) |
| `uv venv --python 3.11 build/py311` | OK (CPython 3.11.15) |
| `uv pip install fastapi==0.165.0 uvicorn==0.55.0 playwright` | OK (playwright 1.66.0, 16 packages) |
| CLI smoke `python -m ratatoss --help` | OK (serve, init, controller, manifest, verify) |
| `tests.test_foundation` | 10 of 11 pass, 1 FAIL |

## SHA256 against source pins

| Artifact | Pin location | Result |
|---|---|---|
| `build/pinned-inputs/windows-amd64/croc.exe` | `ratatoss/transport.py:32` DIRECT_ONLY_WINDOWS_X64_SHA256 | match (cf97a2c0...8944) |
| `build/pinned-inputs/darwin-arm64/croc` | `ratatoss/transport.py:33` DIRECT_ONLY_DARWIN_ARM64_SHA256 | match (a4f22182...9747) |
| `build/pinned-inputs/ratatoss-link/windows-amd64/ratatoss-link.exe` | `ratatoss/link.py:26` LINK_WINDOWS_X64_SHA256 | match (52467015...cb58) |
| `D:/Ratatoss/build/issue-60-inputs/croc_v11.6.5_Windows-64bit.zip` | `packaging/windows/build.py:29` CROC_ARCHIVE_SHA256 | match (ae5b9d24...fffb) |

Not checked against a pin:
- `linux-amd64/croc` (be440f6d...7060)
- `ratatoss-link/darwin-arm64` (21346a30...a3e)
- `ratatoss-link/linux-amd64` (4d918b15...904f)
- `manifest.json` (11bad3a1...5766)

I did not find a pin for these in the three files. I did not compare them with the manifest.

## Failure

`tests.test_foundation.FoundationTests.test_serve_uses_real_http_and_cli_overrides_environment` fails with "Loopback UI did not start".
- The test's connect to `/api/health` times out.
- It fails the same way on a solo rerun (about 10 s), so it is not flaky.
- Cause not investigated. Do not report this test as passing.

## Obstacles

- The context-mode hook truncated reads of MAPDOCS.md, CONTRIBUTING.md and packaging/windows/README.md. I did not read them in full, so any step in them that I skipped is unknown. Denied: `ctx_search`.
- Compound shell commands (`cd && ... | tail`, `find -exec`) were denied and rerun as simple commands.

## Paths

- Pinned inputs: `lab/build/pinned-inputs`
- Hash helper: `lab/build/tools/hash.py`
- Python 3.11 venv: `lab/build/py311`
