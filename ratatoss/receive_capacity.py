"""Estimate the payload capacity needed to receive and publish a file."""

import shutil
from pathlib import Path

from ._store_files import check_path


def _existing_directory(path: Path) -> tuple[Path, int]:
    for directory in (path, *path.parents):
        try:
            return directory, check_path(directory, directory=True).st_dev
        except FileNotFoundError:
            continue
    raise FileNotFoundError(path)


def free_space(path: Path) -> int | None:
    """Free bytes on the volume holding ``path`` (nearest existing parent), or None if unmeasurable."""
    try:
        directory, _ = _existing_directory(Path(path))
        return shutil.disk_usage(directory).free
    except (OSError, ValueError):
        return None


def receive_space(size: int, batches: Path, destination: Path) -> dict | None:
    if type(size) is not int or size < 0:
        return None
    by_volume: dict[int, dict[str, int]] = {}
    try:
        # Croc links verified RX data into store staging, then the store moves it
        # to its batch path. Those paths share a volume and retain one payload copy.
        # Assembly writes a separate full file on the destination volume.
        for path in (batches, destination):
            directory, volume = _existing_directory(path)
            free = shutil.disk_usage(directory).free
            capacity = by_volume.setdefault(volume, {"required_bytes": 0, "free_bytes": free})
            capacity["required_bytes"] += size
            capacity["free_bytes"] = min(capacity["free_bytes"], free)
    except (OSError, ValueError):
        return None

    volumes = list(by_volume.values())
    return {"location": str(destination), "volumes": volumes,
            "sufficient": all(volume["free_bytes"] >= volume["required_bytes"] for volume in volumes)}
