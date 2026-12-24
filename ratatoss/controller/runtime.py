"""SQLite transaction and scheduler lifecycle for one controller process."""

import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from threading import Lock

from ..database import open_database
from ..plars_decision_log import append_lines, dumps
from .connections import reconcile
from .config import ControllerConfig
from .leases import SessionCodes, reset_connections
from .plars import PlarsScheduler
from .registry import Registry, SlotReport
from .schedule import issue_assignments, relay_confirmed, sync_relay_invitations, with_relay_state

LOGGER = logging.getLogger(__name__)


def wall_clock_ms() -> int:
    return time.time_ns() // 1_000_000


def monotonic_clock_ms() -> int:
    return time.monotonic_ns() // 1_000_000


class ControllerRuntime:
    def __init__(self, database: Path, config: ControllerConfig,
                 *, clock: Callable[[], int] = wall_clock_ms,
                 monotonic_clock: Callable[[], int] = monotonic_clock_ms):
        self.database = database
        self.config = config
        self.clock = clock
        self.monotonic_clock = monotonic_clock
        self.codes = SessionCodes()
        self._writer = Lock()
        self._tick_lock = Lock()
        self._slot_reports: dict[str, SlotReport] = {}
        self._plars = PlarsScheduler(config) if config.plars is not None else None
        self._decision_log_failed = False

    def relay_authorized(self, registry: Registry, assignment: Mapping) -> bool:
        """ADR 0003: a relay link carries a batch only for a target that confirmed it."""
        link = assignment["relay_profile"]
        return link not in self.config.schedule.relay_links or relay_confirmed(
            registry, assignment["job_id"], assignment["target_device_id"], link,
        )

    def job_status(self, registry: Registry, device_id: str, job_id: str) -> dict:
        status = with_relay_state(registry, self.config.schedule, self.config.lease_profiles,
                                  registry.job_status(device_id, job_id))
        status["scheduler"] = "PLARS" if self._plars is not None else "fixed"
        return status

    def reconcile(self, registry: Registry, device_id: str, job_id: str, boot_id: str,
                  batch_ids: list[int], *, replay: bool) -> dict:
        return reconcile(registry, device_id, job_id, boot_id, batch_ids, replay=replay)

    def receipt(self, registry: Registry, device_id: str, job_id: str, payload: dict) -> dict:
        return registry.receipt(device_id, job_id, payload)

    def connect(self) -> sqlite3.Connection:
        return open_database(self.database, "controller")

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[Registry]:
        # Keep the heartbeat observations in step with the committed slot counters.
        with self._writer if write else nullcontext(), closing(self.connect()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                registry = Registry(connection, self.clock(), self._slot_reports if write else None)
                yield registry
            if write:
                self._slot_reports.update(registry.pending_slot_reports)

    def startup(self) -> None:
        with self.transaction() as registry:
            reset_connections(registry)
        self._slot_reports.clear()
        self.codes = SessionCodes()

    def tick(self) -> list[str]:
        with self._tick_lock:
            with self.transaction() as registry:
                if self._plars is None:
                    issued = issue_assignments(registry, self.config.schedule, self.config.lease_profiles)
                else:
                    issued, decisions, reservations, modes, receipt_cursor = self._plars.dispatch(
                        registry, self.monotonic_clock(),
                    )
                # Status reads are read-only, so invitations open and close here (issue #179).
                sync_relay_invitations(registry, self.config.schedule, self.config.lease_profiles)
                self.codes.discard_expired(registry.now_ms)
            if self._plars is not None:
                self._plars.reservations = reservations
                self._plars.modes = modes
                self._plars.tick += 1
                if decisions:
                    try:
                        append_lines(self.config.plars.decision_log,
                                     [dumps(record) + "\n" for record in decisions])
                        self._plars.receipt_cursor = receipt_cursor
                        self._decision_log_failed = False
                    except (OSError, ValueError) as error:
                        # A log failure must never stop scheduling. Warn once per outage.
                        if not self._decision_log_failed:
                            LOGGER.warning("PLARS decision log write failed (%s); scheduling continues",
                                           type(error).__name__)
                        self._decision_log_failed = True
            return issued
