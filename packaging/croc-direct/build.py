"""Build the Ratatoss direct-only Croc from the pinned upstream source.

Steps: clone Croc at the pinned commit, apply the Croc patch, vendor the Go
modules, apply the magicsock patch to the vendored Tailscale tree, vet and test
the patched packages, then build reproducible Windows and Linux binaries.

    python packaging/croc-direct/build.py --work <empty dir> --out <dist dir> [--check-pins]
    python packaging/croc-direct/build.py --check-manifest <dist dir>/manifest.json

Requires git and the Go toolchain named in GO_VERSION on PATH. The script only
uses the standard library so CI can run it with the runner's Python.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CROC_REPOSITORY = "https://github.com/schollz/croc.git"
CROC_TAG = "v11.6.5"
CROC_COMMIT = "b97d50e03ed0afd54226052365fe9f5d4f96f5ad"
GO_VERSION = "go1.27.3"
VERSION = "11.6.5-ratatoss.direct.1"
TAILSCALE_MODULE = "tailscale.com"
PATCHES = HERE / "patches"
TARGETS = {
    "windows-amd64": ("windows", "amd64", "croc.exe"),
    "linux-amd64": ("linux", "amd64", "croc"),
}
# Digests of the reproducible build, first produced by CI for PR #92.
PINNED_SHA256 = {
    "windows-amd64": "7fc49b17f0933e29c82360ff34699fdc3c7a9ba9a1893431fa65491bd953f2fb",
    "linux-amd64": "80b092942ecc95d7e0ff0ef8bbe6c64e9610b704e52d9ea4094008852b5b3c51",
}
# Packages the patches touch. vet compiles their tests too.
PATCHED_PACKAGES = ("./src/pakekey", "./src/tailcattransport", "./src/croc", "./src/cli")
TESTS = (("./src/pakekey", "TestRatatoss"), ("./src/tailcattransport", "TestDirectPathLost"))
BUILD_FLAGS = ("-mod=vendor", "-buildvcs=false", "-trimpath", "-tags", "netgo,osusergo",
               "-ldflags=-s -w -buildid=")


def run(*argv: str, cwd: Path, env: dict | None = None, capture: bool = False) -> str:
    print("+", " ".join(argv), flush=True)
    result = subprocess.run(argv, cwd=cwd, env=env, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else ""


def go_env(**extra: str) -> dict:
    # GOTOOLCHAIN=local stops go.mod from switching to another toolchain.
    return {**os.environ, "GOTOOLCHAIN": "local", "GOFLAGS": "-mod=vendor", **extra}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(source: Path) -> None:
    run("git", "clone", "--quiet", "--depth", "1", "--branch", CROC_TAG, CROC_REPOSITORY, str(source),
        cwd=source.parent)
    commit = run("git", "rev-parse", "HEAD", cwd=source, capture=True)
    if commit != CROC_COMMIT:
        raise SystemExit(f"Croc {CROC_TAG} resolved to {commit}, expected {CROC_COMMIT}")
    toolchain = run("go", "env", "GOVERSION", cwd=source, env=go_env(GOFLAGS=""), capture=True)
    if toolchain != GO_VERSION:
        raise SystemExit(f"Go toolchain is {toolchain}, expected {GO_VERSION}")
    run("git", "apply", "--whitespace=nowarn", str(PATCHES / "croc-direct-only.patch"), cwd=source)
    run("go", "mod", "vendor", cwd=source, env=go_env(GOFLAGS=""))
    run("git", "apply", "--whitespace=nowarn", f"--directory=vendor/{TAILSCALE_MODULE}",
        str(PATCHES / "magicsock-direct-only.patch"), cwd=source)


def check(source: Path) -> None:
    run("go", "vet", *PATCHED_PACKAGES, cwd=source, env=go_env())
    for package, pattern in TESTS:
        run("go", "test", "-count=1", "-run", pattern, package, cwd=source, env=go_env())


def build(source: Path, out: Path) -> dict[str, dict]:
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    for name, (goos, goarch, filename) in TARGETS.items():
        directory = out / name
        directory.mkdir(exist_ok=True)
        binary = directory / filename
        run("go", "build", *BUILD_FLAGS, "-o", str(binary), ".", cwd=source,
            env=go_env(CGO_ENABLED="0", GOOS=goos, GOARCH=goarch))
        results[name] = {"file": f"{name}/{filename}", "sha256": sha256(binary),
                         "size": binary.stat().st_size}
    return results


def compare_pins(manifest: dict) -> int:
    """Compare a build manifest with this checkout's patches and pinned digests."""
    problems = []
    patches = {path.name: sha256(path) for path in sorted(PATCHES.glob("*.patch"))}
    if manifest.get("patches") != patches:
        problems.append("the manifest was built from other patches")
    for key, expected in (("croc_commit", CROC_COMMIT), ("go", GO_VERSION), ("version", VERSION)):
        if manifest.get(key) != expected:
            problems.append(f"{key} is {manifest.get(key)!r}, expected {expected!r}")
    binaries = manifest.get("binaries", {})
    for name, pinned in PINNED_SHA256.items():
        built = binaries.get(name, {}).get("sha256")
        if not pinned:
            problems.append(f"{name} has no pinned digest yet (built {built})")
        elif built != pinned:
            problems.append(f"{name} built {built}, pinned {pinned}")
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("Build matches the pinned digests")
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check-manifest", type=Path,
                        help="Only compare an existing manifest.json with the pins and exit")
    parser.add_argument("--work", type=Path, help="Empty directory for the source tree")
    parser.add_argument("--out", type=Path, help="Directory for binaries and the manifest")
    parser.add_argument("--check-pins", action="store_true",
                        help="Fail when a pinned digest differs from the build")
    args = parser.parse_args()
    if args.check_manifest is not None:
        return compare_pins(json.loads(args.check_manifest.read_text(encoding="utf-8")))
    if args.work is None or args.out is None:
        parser.error("--work and --out are required to build")
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        raise SystemExit("--work must be an empty directory")
    if shutil.which("go") is None or shutil.which("git") is None:
        raise SystemExit("git and go must be on PATH")
    source = work / "croc"
    prepare(source)
    check(source)
    results = build(source, args.out.resolve())
    manifest = {
        "croc_tag": CROC_TAG, "croc_commit": CROC_COMMIT, "go": GO_VERSION, "version": VERSION,
        "patches": {path.name: sha256(path) for path in sorted(PATCHES.glob("*.patch"))},
        "binaries": results,
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    status = compare_pins(manifest)
    return status if args.check_pins else 0


if __name__ == "__main__":
    raise SystemExit(main())
