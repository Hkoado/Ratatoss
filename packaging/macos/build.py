"""Produce an Apple Silicon disk image and its review manifest."""

import argparse
import hashlib
import importlib.metadata
import json
import platform
import plistlib
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
from ratatoss.link import LINK_VERSION, verify_link_executable
from ratatoss.transport import CROC_VERSION, DARWIN_ARM64_SHA256, DIRECT_ONLY_DARWIN_ARM64_SHA256, DIRECT_ONLY_VERSION

ARCHIVE_SHA256 = "b6a6da6c6a21bd5a3723003295cf232da281d3767687f5731725c6c4360e1015"
# Matches the Apple Silicon binary produced by packaging/croc-direct/build.py.
LINK_SHA256 = "21346a3034665a2305cc60228e2cee76ad08e463f7ae166d6f56996e7a8a3174"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_licenses(target):
    target.mkdir()
    shutil.copyfile(Path(sysconfig.get_path("stdlib")) / "LICENSE.txt", target / "Python-LICENSE.txt")
    versions = {}
    for line in (HERE / "requirements-build.txt").read_text().splitlines():
        name, pin = line.split("==")
        dist = importlib.metadata.distribution(name)
        if dist.version != pin:
            raise ValueError(f"Expected {name}=={pin}, found {dist.version}")
        versions[name] = pin
        notices = [p for p in dist.files if p.parts[0].endswith(".dist-info")
                   and ("licenses" in p.parts or p.name.upper().startswith(("LICENSE", "COPYING")))]
        if not notices:
            raise ValueError(f"Missing license for {name}")
        for notice in notices:
            destination = target / name / Path(*notice.parts[1:])
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(notice.locate(), destination)
    return versions


def add_croc(archive, contents, licenses):
    if digest(archive) != ARCHIVE_SHA256:
        raise ValueError("Croc archive SHA-256 mismatch")
    binary = contents / "MacOS" / "croc"
    with tarfile.open(archive, "r:gz") as release:
        for name in ("croc", "LICENSE", "THIRD_PARTY_NOTICES.md", "src/codephrase/wordlists/LICENSE.txt"):
            target = binary if name == "croc" else licenses / "croc" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with release.extractfile(name) as source, target.open("wb") as dest:
                shutil.copyfileobj(source, dest)
    if digest(binary) != DARWIN_ARM64_SHA256:
        raise ValueError("Croc executable SHA-256 mismatch")
    binary.chmod(0o755)
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    if version != f"croc version {CROC_VERSION}":
        raise ValueError(f"Unexpected Croc version {version}")


def add_link(link_binary, contents):
    binary = contents / "MacOS" / "ratatoss-link"
    shutil.copyfile(link_binary, binary)
    binary.chmod(0o755)
    checksum = verify_link_executable(binary, expected_sha256=LINK_SHA256)
    return {"version": LINK_VERSION, "executable_sha256": checksum}


def add_direct_croc(direct_binary, contents):
    binary = contents / "MacOS" / "croc-direct"
    shutil.copyfile(direct_binary, binary)
    checksum = digest(binary)
    if checksum != DIRECT_ONLY_DARWIN_ARM64_SHA256:
        raise ValueError("Direct-only Croc executable SHA-256 mismatch")
    binary.chmod(0o755)
    version = subprocess.check_output([binary, "--version"], text=True, timeout=10).strip()
    if version != f"croc version {DIRECT_ONLY_VERSION}":
        raise ValueError(f"Unexpected direct-only Croc version {version}")
    return {"version": DIRECT_ONLY_VERSION, "executable_sha256": checksum}


def build(archive, link_binary=None, direct_binary=None):
    if sys.platform != "darwin" or platform.machine() != "arm64" or sys.version_info[:2] != (3, 11):
        raise ValueError("Use arm64 Python 3.11 on macOS")
    if (link_binary is None) != (direct_binary is None):
        raise ValueError("The Paired installer requires both ratatoss-link and direct-only Croc")
    mode = "paired" if link_binary is not None else "starter"
    product = "Ratatoss Full" if mode == "paired" else "Ratatoss Starter"
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    work = ROOT / "build" / "macos"
    output = ROOT / "dist" / "macos"
    work.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        stage = Path(tmp)
        static = ROOT / "ratatoss" / "static"
        # Package the runtime assets at the top level, as the wheel does.
        static_args = [arg for path in sorted(static.iterdir()) if path.is_file()
                       for arg in ("--add-data", f"{path}:ratatoss/static")]
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--windowed", "--onedir", "--noupx",
            "--target-architecture", "arm64", "--name", "Ratatoss", "--osx-bundle-identifier",
            f"com.ratatoss.{mode}", "--paths", str(ROOT), "--specpath", str(stage),
            "--workpath", str(stage / "work"), "--distpath", str(stage / "dist"),
            *static_args,
            "--add-data", f"{ROOT / 'spec/db/node.sql'}:ratatoss/_sql",
            "--add-data", f"{ROOT / 'spec/db/controller.sql'}:ratatoss/_sql", HERE / "launcher.py",
        ], cwd=ROOT, check=True)
        image_root = stage / "image"
        image_root.mkdir()
        app = (stage / "dist/Ratatoss.app").rename(image_root / "Ratatoss.app")
        contents = app / "Contents"
        plist = contents / "Info.plist"
        info = plistlib.loads(plist.read_bytes())
        info.update(CFBundleShortVersionString=version, CFBundleVersion=version, LSUIElement=True)
        plist.write_bytes(plistlib.dumps(info))
        licenses = contents / "Resources" / "licenses"
        packages = copy_licenses(licenses)
        add_croc(archive, contents, licenses)
        if mode == "paired":
            link = add_link(link_binary, contents)
            direct_croc = add_direct_croc(direct_binary, contents)
            operator = contents / "Resources" / "Operator"
            shutil.copytree(HERE / "operator", operator)
            (image_root / "Applications").symlink_to("/Applications")
            (image_root / "HUONG-DAN.txt").symlink_to((operator / "HUONG-DAN.txt").relative_to(image_root))
        subprocess.run(["codesign", "--force", "--sign", "-", app], check=True)
        subprocess.run(["codesign", "--verify", "--deep", "--strict", app], check=True)
        image = stage / f"{product.replace(' ', '-')}-{version}-macos-arm64.dmg"
        subprocess.run(["hdiutil", "create", "-fs", "HFS+", "-format", "UDZO", "-volname",
                        product, "-srcfolder", image_root, image], check=True)
        manifest = {
            "application_version": version, "mode": mode, "architecture": "arm64",
            "source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "source_dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
            "build_os": platform.mac_ver()[0], "build_os_version": platform.version(),
            "python_runtime": platform.python_version(), "python_packages": packages,
            "croc": {"version": CROC_VERSION, "archive_sha256": ARCHIVE_SHA256,
                     "executable_sha256": DARWIN_ARM64_SHA256},
            "disk_image": {"file": image.name, "sha256": digest(image), "signature": "unsigned"},
            "app_signature": "ad-hoc", "notarized": False,
            "licenses": sorted(p.relative_to(licenses).as_posix() for p in licenses.rglob("*") if p.is_file()),
        }
        if mode == "paired":
            manifest["ratatoss_link"] = link
            manifest["croc_direct_only"] = direct_croc
            manifest["operator_files"] = sorted(path.name for path in operator.iterdir())
        record = image.with_suffix(".manifest.json")
        record.write_text(json.dumps(manifest, indent=2) + "\n")
        image.replace(output / image.name)
        record.replace(output / record.name)
        print(output / image.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--croc-archive", required=True, type=Path)
    parser.add_argument("--link-binary", type=Path,
                        help="Pinned darwin-arm64 ratatoss-link binary for the Paired installer")
    parser.add_argument("--direct-binary", type=Path,
                        help="Pinned darwin-arm64 Croc direct-only binary for the Paired installer")
    args = parser.parse_args()
    if (args.link_binary is None) != (args.direct_binary is None):
        parser.error("--link-binary and --direct-binary must be used together")
    build(args.croc_archive.resolve(strict=True),
          args.link_binary.resolve(strict=True) if args.link_binary else None,
          args.direct_binary.resolve(strict=True) if args.direct_binary else None)
