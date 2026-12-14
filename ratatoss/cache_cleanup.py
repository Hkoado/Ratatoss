"""Retire closed private cache payloads without altering job history."""

from pathlib import Path
from time import time_ns
from uuid import UUID

from ._cache_files import removal_supported, remove_cache_file
from ._store_files import check_path, sync_directory

DAY_MS = 86_400_000


MAX_RETENTION_DAYS = 36_500


def cache_retention_days(value: str | None) -> int | None:
    """Return the configured days, None when unset, or raise ValueError for a malformed value."""
    if value in (None, ""):
        return None
    # ASCII digits only: int() would also accept signs, underscores, padding and non-ASCII digits.
    if not (value.isascii() and value.isdigit()) or int(value) > MAX_RETENTION_DAYS:
        raise ValueError(f"RATATOSS_CACHE_RETENTION_DAYS must be an integer from 0 to {MAX_RETENTION_DAYS}")
    return int(value)


def _canonical_uuid(value):
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _cache_paths(store, db, job):
    job_id = job["job_id"]
    paths = set()
    if job["role"] == "SOURCE":
        source = store._directory(job_id) / "source.bin"
        if job["source_snapshot_path"] and Path(job["source_snapshot_path"]) == source:
            paths.add(source)
    else:
        for batch in db.execute("SELECT batch_id, storage_path FROM local_batches WHERE job_id = ?", (job_id,)):
            path = store._batch_path(job_id, batch["batch_id"])
            if batch["storage_path"] and Path(batch["storage_path"]) == path:
                paths.add(path)
    for attempt in db.execute(
        "SELECT assignment_id, staging_path FROM local_attempts WHERE job_id = ? AND role = 'RX'", (job_id,)
    ):
        assignment_id = attempt["assignment_id"]
        if _canonical_uuid(assignment_id):
            path = store._receive_path(job_id, assignment_id)
            if Path(attempt["staging_path"]) == path:
                paths.add(path)
    return paths


def _user_deliveries(db):
    paths = {Path(path) for (path,) in db.execute("SELECT intended_path FROM delivery")}
    identities = set()
    for path in paths:
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            # If a delivery cannot be identified, this scan cannot rule out an alias.
            return None
        identities.add((info.st_dev, info.st_ino))
    return paths, identities


def _cache_file(path):
    try:
        info = check_path(path)
    except (OSError, ValueError):
        return None
    if info.st_nlink == 1 and info.st_ino:
        return info
    return None


def _queued_intent(store, job_id):
    for directory in ("controller-publications", "publications", "withdrawals"):
        path = store.root / directory / f"{job_id}.json"
        try:
            check_path(path.parent, directory=True)
            path.lstat()
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return True
        return True
    return False


def scan_cache(store, retention_days: int | None, busy_jobs: frozenset[str], *, remove: bool = False):
    """Return total, reclaimable and removed logical bytes from private files."""
    now_ms = time_ns() // 1_000_000
    cutoff = now_ms - DAY_MS * (retention_days or 0)
    can_remove = removal_supported()
    with store._db() as db:
        jobs = [job_id for (job_id,) in db.execute("SELECT job_id FROM local_jobs")]
    total = reclaimable = removed = 0
    for job_id in jobs:
        if not _canonical_uuid(job_id):
            continue
        with store._job_lock(job_id, delivery=True), store._job_lock(job_id), store._db() as db:
            job = db.execute("SELECT * FROM local_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if job is None:
                continue
            closed = job["closed_at_ms"]
            eligible = (can_remove and closed is not None and closed <= cutoff and job_id not in busy_jobs
                        and all(active_job != job_id for active_job, _ in store._active_tx.copy())
                        and not _queued_intent(store, job_id)
                        and db.execute("""SELECT 1 FROM outbox WHERE job_id = ?
                            UNION ALL SELECT 1 FROM local_attempts WHERE job_id = ? AND closed_at_ms IS NULL
                            UNION ALL SELECT 1 FROM delivery WHERE job_id = ? AND state = 'PUBLISHING'
                            LIMIT 1""", (job_id, job_id, job_id)).fetchone() is None)
            if remove and not eligible:
                continue
            candidates = {path: info for path in _cache_paths(store, db, job) if (info := _cache_file(path))}
            if not candidates:
                continue
            protected = _user_deliveries(db)
            if protected is None:
                continue
            final_paths, final_ids = protected
            directory_changed = False
            for path, info in candidates.items():
                identity = (info.st_dev, info.st_ino)
                if path in final_paths or identity in final_ids:
                    continue
                total += info.st_size
                if not eligible:
                    continue
                reclaimable += info.st_size
                if remove:
                    try:
                        size = remove_cache_file(path, info)
                    except OSError:
                        continue
                    removed += size
                    directory_changed |= size > 0
            if directory_changed:
                try:
                    sync_directory(store._directory(job_id))
                except OSError:
                    # A later scan measures only paths still present after a retry or restart.
                    pass
    return total, reclaimable, removed
