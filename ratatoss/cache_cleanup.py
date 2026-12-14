"""Retire closed private cache payloads without altering job history."""

from pathlib import Path
from time import time_ns
from uuid import UUID

from ._cache_files import QUARANTINE_PREFIX, is_quarantine_name, removal_supported, remove_cache_file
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


# Proposed value (not measured): a job closed this recently may still have a worker that has been
# cancelled but not yet exited, so no cache is retired before this grace has passed.
CLOSE_GRACE_SECONDS = 60
MAX_GRACE_SECONDS = 86_400
PART_PATTERNS = ("rx-*.part", "tx-*.part", "source.part")


def close_grace_ms(value: str | None) -> int:
    """Grace after closure in ms; unset or malformed values fall back to the safe default."""
    if value and value.isascii() and value.isdigit():
        digits = value.lstrip("0") or "0"
        if len(digits) <= len(str(MAX_GRACE_SECONDS)):
            seconds = int(digits)
            if seconds <= MAX_GRACE_SECONDS:
                return seconds * 1000
    return CLOSE_GRACE_SECONDS * 1000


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
            # A batch demoted to CORRUPT has no storage_path but its canonical file stays on disk.
            if batch["storage_path"] is None or Path(batch["storage_path"]) == path:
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


def _quarantines(store, job_id):
    """Retirement directories of the job, without following links."""
    directory = store._directory(job_id)
    try:
        check_path(directory, directory=True)
        found = sorted(directory.glob(f"{QUARANTINE_PREFIX}*"))
    except (OSError, ValueError):
        return []
    valid = []
    for quarantine in found:
        try:
            check_path(quarantine, directory=True)
        except (OSError, ValueError):
            continue
        if is_quarantine_name(quarantine.name):
            valid.append(quarantine)
    return valid


def _orphan_parts(store, job_id, owned, quarantines=()):
    """Leftover staging of a closed job: private files, or a link to one of the job's own cache files.

    Looks in the job directory and in its retirement directories (an interrupted removal of a part).
    Paths already owned through the database are measured as cache files, never twice.
    """
    directory = store._directory(job_id)
    try:
        check_path(directory, directory=True)
        names = sorted(path for pattern in PART_PATTERNS for path in directory.glob(pattern))
        names += sorted(path for quarantine in quarantines for pattern in PART_PATTERNS
                        for path in quarantine.glob(pattern))
    except (OSError, ValueError):
        return {}
    own_ids = set()
    for path in owned:
        try:
            info = check_path(path)
        except (OSError, ValueError):
            continue
        own_ids.add((info.st_dev, info.st_ino))
    parts = {}
    for path in names:
        if path in owned:
            continue
        try:
            info = check_path(path)
        except (OSError, ValueError):
            continue
        if not info.st_ino:
            continue
        if info.st_nlink == 1 or (info.st_nlink == 2 and (info.st_dev, info.st_ino) in own_ids):
            parts[path] = info
    return parts


def _retired(owned, quarantines):
    """Owned cache files stranded by an interrupted removal, and empty retirement directories.

    A verified file waits in `.cache-retire-<hex>/` under its own name. Only a name the job owns is
    recognised; the `payload` entry of an unrestorable replacement is never listed.
    """
    names = {path.name for path in owned}
    files, empties = {}, []
    for quarantine in quarantines:
        try:
            entries = list(quarantine.iterdir())
        except OSError:
            continue
        if not entries:
            empties.append(quarantine)
        for entry in entries:
            if entry.name in names and (info := _cache_file(entry)):
                files[entry] = info
    return files, empties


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


def scan_cache(store, retention_days: int | None, busy, *, remove: bool = False,
               grace_ms: int = CLOSE_GRACE_SECONDS * 1000):
    """Return total, reclaimable and removed logical bytes from private files.

    `busy` is a job-id collection or a callable evaluated under the job lock, so a worker that
    started or is still stopping is seen at the moment of removal. Raises OSError when the user's
    delivered files cannot all be identified, so a caller never mistakes that for an empty cache.
    """
    is_busy = busy if callable(busy) else busy.__contains__
    now_ms = time_ns() // 1_000_000
    cutoff = now_ms - max(DAY_MS * (retention_days or 0), grace_ms)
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
            # A closed job never publishes again, so a stale PUBLISHING row does not hold its cache.
            quiescent = (can_remove and closed is not None and not is_busy(job_id)
                         and all(active_job != job_id for active_job, _ in store._active_tx.copy())
                         and not _queued_intent(store, job_id)
                         and db.execute("""SELECT 1 FROM outbox WHERE job_id = ?
                            UNION ALL SELECT 1 FROM local_attempts WHERE job_id = ? AND closed_at_ms IS NULL
                            LIMIT 1""", (job_id, job_id)).fetchone() is None)
            eligible = quiescent and closed <= cutoff
            if remove and not eligible:
                continue
            owned = _cache_paths(store, db, job)
            quarantines = _quarantines(store, job_id)
            retired, empties = _retired(owned, quarantines)
            candidates = {path: info for path in (*owned, *retired) if (info := _cache_file(path))}
            parts = _orphan_parts(store, job_id, owned, quarantines) if quiescent else {}
            if not candidates and not parts and not (eligible and remove and empties):
                continue
            protected = _user_deliveries(db)
            if protected is None:
                raise OSError("Delivered files could not all be identified")
            final_paths, final_ids = protected
            directory_changed = False
            for path, info in parts.items():
                if path in final_paths or (info.st_dev, info.st_ino) in final_ids:
                    continue
                # A shared part holds no bytes of its own: removal frees them via the linked batch, which
                # a removing scan measures afresh. A read-only scan reports them here.
                shared = info.st_nlink > 1 and remove
                if not shared:
                    total += info.st_size
                if not eligible:
                    continue
                if not shared:
                    reclaimable += info.st_size
                if remove:
                    try:
                        size = remove_cache_file(path, info)
                    except OSError:
                        continue
                    removed += 0 if info.st_nlink > 1 else size
                    directory_changed |= bool(size)
            if remove and parts:
                # Dropping a staging link leaves the batch with a single name; measure it afresh.
                candidates = {path: info for path in (*owned, *retired) if (info := _cache_file(path))}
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
            if eligible and remove:
                for quarantine in quarantines:
                    try:
                        # Re-checked just before: a directory swapped for a link is never removed.
                        check_path(quarantine, directory=True)
                        quarantine.rmdir()
                        directory_changed = True
                    except (OSError, ValueError):
                        # Still holds an entry, or was swapped for a link: left for the next scan.
                        pass
            if directory_changed:
                try:
                    sync_directory(store._directory(job_id))
                except OSError:
                    # A later scan measures only paths still present after a retry or restart.
                    pass
    return total, reclaimable, removed
