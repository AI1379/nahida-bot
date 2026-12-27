"""Small, disposable time series. All methods run off the asyncio thread."""

from __future__ import annotations

import math
import shutil
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from threading import Lock

import structlog

from nahida_bot.core.performance.models import (
    Dashboard,
    Instance,
    Metric,
    Report,
    Sample,
    iso,
)

logger = structlog.get_logger(__name__)
Observation = tuple[float, str, float, bool]
_MIB = 1024 * 1024
_MAX_POINTS = 180
_SCHEMA = """
CREATE TABLE IF NOT EXISTS boots (
    id TEXT PRIMARY KEY, meta TEXT NOT NULL, last REAL NOT NULL, lost REAL
);
CREATE TABLE IF NOT EXISTS samples (
    boot TEXT NOT NULL, at REAL NOT NULL, sample TEXT NOT NULL, dropped INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS timings (
    boot TEXT NOT NULL, at REAL NOT NULL, metric TEXT NOT NULL, ms REAL NOT NULL, failed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sample_window ON samples(boot,at);
CREATE INDEX IF NOT EXISTS timing_window ON timings(boot,at);
CREATE INDEX IF NOT EXISTS sample_expiry ON samples(at);
CREATE INDEX IF NOT EXISTS timing_expiry ON timings(at);
"""


class History:
    """One writer per application, serialized with dashboard reads, never the main DB."""

    def __init__(self, path: Path | None, *, max_mib: int, retention_hours: int):
        self._path = path
        self._retention = retention_hours * 3600
        self._budget = max_mib * _MIB
        self._lock = Lock()
        self._db: sqlite3.Connection | None = None
        self.persistent = False

    def _open(self) -> sqlite3.Connection:
        if self._db is not None:
            return self._db
        path = self._path
        if path is not None:
            if (
                path.is_symlink()
                or shutil.disk_usage(path.parent).free < self._budget + 256 * _MIB
            ):
                raise OSError("performance history unavailable")
        else:
            self._budget = min(self._budget, 8 * _MIB)
        db = sqlite3.connect(path or ":memory:", timeout=0.25, check_same_thread=False)
        try:
            page = db.execute("PRAGMA page_size").fetchone()[0]
            limit = self._budget // page
            actual = db.execute(f"PRAGMA max_page_count={limit}").fetchone()[0]
            if actual > limit:
                raise OSError("existing history exceeds the configured limit")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA temp_store=MEMORY")
            db.executescript(_SCHEMA)
        except Exception:
            db.close()
            raise
        self.persistent = path is not None
        self._db = db
        return db

    def _degrade(self) -> None:
        if self._path is not None:
            logger.warning("performance.history_in_memory")
        if self._db is not None:
            self._db.close()
        self._db = self._path = None
        self.persistent = False

    def append(
        self,
        instance: Instance,
        at: float,
        sample: Sample,
        events: list[Observation],
        dropped: int,
    ) -> None:
        with self._lock:
            try:
                self._write(instance, at, sample, events, dropped)
            except (sqlite3.Error, OSError):
                # Failure to save telemetry must not prevent startup or database writes.
                self._degrade()
                self._write(instance, at, sample, events, dropped)

    def _write(
        self,
        instance: Instance,
        at: float,
        sample: Sample,
        events: list[Observation],
        dropped: int,
    ) -> None:
        db = self._open()
        if (
            self._path is not None
            and shutil.disk_usage(self._path.parent).free < 256 * _MIB
        ):
            raise OSError("insufficient space for performance history")
        with db:
            # Count limits leave headroom for indexes, variance in row size and a
            # new batch. SQLite max_page_count is the final backstop.
            for table, row_bytes in (("samples", 1024), ("timings", 512)):
                # Mark partial historical windows even when retention expired
                # only the beginning of the comparison boot's requested window.
                cutoff = at - self._retention
                db.execute(
                    f"UPDATE boots SET lost=max(coalesce(lost,0),?) WHERE id IN "
                    f"(SELECT DISTINCT boot FROM {table} WHERE at < ?)",
                    (cutoff, cutoff),
                )
                db.execute(f"DELETE FROM {table} WHERE at < ?", (cutoff,))
                incoming = 1 if table == "samples" else len(events)
                cut = db.execute(
                    f"SELECT max(rowid) - ? FROM {table}",
                    (self._budget // row_bytes - incoming,),
                ).fetchone()[0]
                if cut and cut > 0:
                    for boot, stamp in db.execute(
                        f"SELECT boot, max(at) FROM {table} WHERE rowid <= ? GROUP BY boot",
                        (cut,),
                    ):
                        db.execute(
                            "UPDATE boots SET lost=max(coalesce(lost,0),?) WHERE id=?",
                            (stamp, boot),
                        )
                    db.execute(f"DELETE FROM {table} WHERE rowid <= ?", (cut,))
            db.execute(
                "DELETE FROM boots WHERE NOT EXISTS (SELECT 1 FROM samples WHERE boot=boots.id)"
            )
            db.execute(
                "INSERT INTO boots(id,meta,last) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET last=excluded.last",
                (instance.id, instance.model_dump_json(), at),
            )
            db.execute(
                "INSERT INTO samples VALUES(?,?,?,?)",
                (instance.id, at, sample.model_dump_json(), dropped),
            )
            db.executemany(
                "INSERT INTO timings VALUES(?,?,?,?,?)",
                ((instance.id, *row) for row in events),
            )

    def _report(
        self,
        db: sqlite3.Connection,
        inst: Instance,
        end: float,
        minutes: int,
        lost: float | None,
    ) -> Report:
        start = end - minutes * 60
        params = (inst.id, start, end)
        window = "WHERE boot=? AND at BETWEEN ? AND ?"
        count, dropped = db.execute(
            "SELECT count(*), coalesce(sum(dropped),0) FROM samples " + window, params
        ).fetchone()
        stride = max(1, math.ceil(count / _MAX_POINTS))
        # Work backwards: always return the most recent point even if decimated.
        samples = [
            Sample.model_validate_json(row[0])
            for i, row in enumerate(
                db.execute(
                    "SELECT sample FROM samples "
                    + window
                    + " ORDER BY at DESC,rowid DESC",
                    params,
                )
            )
            if i % stride == 0
        ]
        values: dict[str, list[float]] = defaultdict(list)
        failures: Counter[str] = Counter()
        for name, ms, failed in db.execute(
            "SELECT metric,ms,failed FROM timings " + window, params
        ):
            values[name].append(ms)
            failures[name] += failed
        return Report(
            instance=inst,
            samples=samples[::-1],
            dropped=dropped,
            truncated=(lost is not None and lost >= start)
            or minutes * 60 > self._retention,
            metrics={
                name: Metric.summarize(items, failures[name])
                for name, items in values.items()
            },
        )

    def dashboard(
        self,
        instance: Instance,
        now: float,
        minutes: int,
        baseline_id: str | None,
        interval: int,
    ) -> Dashboard:
        with self._lock:
            result = Dashboard(
                enabled=True,
                persistent=self.persistent,
                interval_seconds=interval,
                window_minutes=minutes,
                generated_at=iso(now),
                current=Report(instance=instance),
            )
            db = self._db
            if db is None:
                return result
            try:
                row = db.execute(
                    "SELECT last,lost FROM boots WHERE id=?", (instance.id,)
                ).fetchone()
                if row:
                    live = instance.model_copy(update={"last_seen": iso(row[0])})
                    result.current = self._report(db, live, now, minutes, row[1])
                for raw, last, lost in db.execute(
                    "SELECT meta,last,lost FROM boots WHERE id<>? AND last>=? ORDER BY last DESC LIMIT 24",
                    (instance.id, now - self._retention),
                ):
                    previous = Instance.model_validate_json(raw)
                    previous.last_seen = iso(last)
                    result.available.append(previous)
                    if result.baseline is None and baseline_id in (None, previous.id):
                        result.baseline = self._report(
                            db, previous, last, minutes, lost
                        )
            except (sqlite3.Error, ValueError):
                self._degrade()
                result.persistent = False
            return result

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
