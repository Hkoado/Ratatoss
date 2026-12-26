"""Build the Ratatoss direct-only Croc from the pinned upstream source.

Steps: clone Croc at the pinned commit, apply the Croc patch, vendor the Go
modules, apply the magicsock patch to the vendored Tailscale tree, vet and test
the patched packages, then build reproducible Windows, Linux and macOS binaries.

The same tree then builds the ratatoss-link control-channel sidecar (#98,
ADR 0004 §2): its sources are copied to cmd/ratatoss-link and its Tailcat
additions to internal/tailcat only after Croc is built, so the pinned Croc
digests stay the same.

    python packaging/croc-direct/build.py --work <empty dir> --out <dist dir> [--check-pins]
    python packaging/croc-direct/build.py --check-manifest <dist dir>/manifest.json

Requires git and the Go toolchain named in GO_VERSION on PATH. The script only
uses the standard library so CI can run it with the runner's Python.
"""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CROC_REPOSITORY = "https://github.com/schollz/croc.git"
CROC_TAG = "v11.6.5"
CROC_COMMIT = "b97d50e03ed0afd54226052365fe9f5d4f96f5ad"
GO_VERSION = "go1.27.3"
VERSION = "11.6.5-ratatoss.direct.6"
TAILSCALE_MODULE = "tailscale.com"
PATCHES = HERE / "patches"
TARGETS = {
    "windows-amd64": ("windows", "amd64", "croc.exe"),
    "linux-amd64": ("linux", "amd64", "croc"),
    "darwin-arm64": ("darwin", "arm64", "croc"),
}
# Digests of the reproducible build, first produced by CI for PR #92.
PINNED_SHA256 = {
    "windows-amd64": "ada16913caaa225c2718dbda4879edb4087def4e2d3a252abca738530d06bb9b",
    "linux-amd64": "801f1107658f8ad42888f5588a0b3adb46b84c2a67179820f847954cd430937d",
    "darwin-arm64": "659e4bdb7414cfe10bc6dc721e851ceaac1aea5e6c11d8763c6616776ab5dd97",
}
LINK_SOURCE = HERE / "ratatoss-link"
LINK_VERSION = "1.0.0-ratatoss.3"
LINK_TARGETS = {
    "windows-amd64": ("windows", "amd64", "ratatoss-link.exe"),
    "linux-amd64": ("linux", "amd64", "ratatoss-link"),
    "darwin-arm64": ("darwin", "arm64", "ratatoss-link"),
}
# Reproducible ratatoss-link digests, last rebuilt for #179.
PINNED_LINK_SHA256 = {
    "windows-amd64": "bdfc61cb55796d990ea24e8b0f7288e3693e99e70fb461c27a93dbd598e23995",
    "linux-amd64": "dd470ee9bbeff81c945761b054088d271000333eb4d3c5f0f0eb72880431c716",
    "darwin-arm64": "80aa829944106cd43cd253528ed14efa74e409e8034cfa8d6025d92575626777",
}
# Packages the patches touch. vet compiles their tests too.
PATCHED_PACKAGES = ("./internal/tailcat", "./src/pakekey", "./src/tailcattransport", "./src/croc", "./src/cli")
TESTS = (("./internal/tailcat", "TestRatatoss"), ("./src/pakekey", "TestRatatoss"), ("./src/tailcattransport", "TestDirectPath"),
         ("tailscale.com/wgengine/magicsock", "TestRatatossRXRoute"))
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


def link_sources() -> dict[str, str]:
    return {path.relative_to(LINK_SOURCE).as_posix(): sha256(path)
            for path in sorted(LINK_SOURCE.rglob("*.go"))}


def add_link(source: Path) -> None:
    """Copy the sidecar into the tree that has already built the pinned Croc."""
    command = source / "cmd" / "ratatoss-link"
    command.mkdir(parents=True)
    for path in sorted(LINK_SOURCE.glob("*.go")):
        shutil.copyfile(path, command / path.name)
    shutil.copyfile(LINK_SOURCE / "tailcat" / "ratatoss_link.go", source / "internal" / "tailcat" / "ratatoss_link.go")
    run("go", "vet", "./cmd/ratatoss-link", "./internal/tailcat", cwd=source, env=go_env())
    run("go", "test", "-count=1", "./cmd/ratatoss-link", cwd=source, env=go_env())


def build_link(source: Path, out: Path) -> dict[str, dict]:
    results = {}
    for name, (goos, goarch, filename) in LINK_TARGETS.items():
        directory = out / "ratatoss-link" / name
        directory.mkdir(parents=True, exist_ok=True)
        binary = directory / filename
        run("go", "build", *BUILD_FLAGS, "-o", str(binary), "./cmd/ratatoss-link", cwd=source,
            env=go_env(CGO_ENABLED="0", GOOS=goos, GOARCH=goarch))
        results[name] = {"file": f"ratatoss-link/{name}/{filename}", "sha256": sha256(binary),
                         "size": binary.stat().st_size}
    native = {("Linux", "x86_64"): "linux-amd64", ("Linux", "amd64"): "linux-amd64",
              ("Darwin", "arm64"): "darwin-arm64"}.get((platform.system(), platform.machine()))
    if native is not None:
        observed = run(str(out / results[native]["file"]), "--version", cwd=out, capture=True)
        if observed != f"ratatoss-link version {LINK_VERSION}":
            raise SystemExit(f"ratatoss-link reported {observed!r}, expected version {LINK_VERSION}")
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
    link = manifest.get("ratatoss_link", {})
    if link.get("version") != LINK_VERSION:
        problems.append(f"ratatoss-link version is {link.get('version')!r}, expected {LINK_VERSION!r}")
    if link.get("sources") != link_sources():
        problems.append("the manifest was built from other ratatoss-link sources")
    for name, pinned in PINNED_LINK_SHA256.items():
        built = link.get("binaries", {}).get(name, {}).get("sha256")
        if not pinned:
            problems.append(f"ratatoss-link {name} has no pinned digest yet (built {built})")
        elif built != pinned:
            problems.append(f"ratatoss-link {name} built {built}, pinned {pinned}")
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
    add_link(source)
    link = build_link(source, args.out.resolve())
    manifest = {
        "croc_tag": CROC_TAG, "croc_commit": CROC_COMMIT, "go": GO_VERSION, "version": VERSION,
        "patches": {path.name: sha256(path) for path in sorted(PATCHES.glob("*.patch"))},
        "binaries": results,
        "ratatoss_link": {"version": LINK_VERSION, "sources": link_sources(), "binaries": link},
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest, indent=2))
    status = compare_pins(manifest)
    return status if args.check_pins else 0


if __name__ == "__main__":
    raise SystemExit(main())
