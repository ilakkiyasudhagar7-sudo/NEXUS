"""Isolated SQLite Ground-Truth Ledger for NEXUS experiments.

Only the privileged fault_injector / experiment_runner and post-run eval/
should ever access this database. Control-plane components must never read it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

from schemas.models import ExperimentConfig, FaultClass, GroundTruthEvent, TargetType

DEFAULT_LEDGER_PATH = Path("/var/lib/nexus/ground_truth/ledger.db")


class GroundTruthLedger:
    """Append-oriented SQLite WAL ledger storing fault-injection ground truth."""

    def __init__(self, db_path: str | Path = DEFAULT_LEDGER_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY,
                    seed INTEGER NOT NULL,
                    config_json TEXT NOT NULL,
                    started_ns INTEGER NOT NULL,
                    ended_ns INTEGER
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ground_truth_events (
                    event_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    fault_class TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    t_inject_ns INTEGER NOT NULL,
                    t_clear_ns INTEGER,
                    cleaned_up INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (experiment_id) REFERENCES experiments(experiment_id)
                )
                """
            )
        if os.name == "posix":
            os.chmod(self.db_path, stat.S_IRUSR | stat.S_IWUSR)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{self.db_path}{suffix}")
                if sidecar.exists():
                    os.chmod(sidecar, stat.S_IRUSR | stat.S_IWUSR)

    def record_experiment_start(self, config: ExperimentConfig, started_ns: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM ground_truth_events WHERE experiment_id = ?",
                (config.experiment_id,),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO experiments (experiment_id, seed, config_json, started_ns, ended_ns)
                VALUES (?, ?, ?, ?, NULL)
                """,
                (config.experiment_id, config.seed, config.model_dump_json(), started_ns),
            )

    def record_experiment_end(self, experiment_id: str, ended_ns: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE experiments SET ended_ns = ? WHERE experiment_id = ?",
                (ended_ns, experiment_id),
            )

    def record_fault_inject(self, event: GroundTruthEvent) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ground_truth_events (
                    event_id, experiment_id, fault_class, target_type, target_id,
                    params_json, t_inject_ns, t_clear_ns, cleaned_up, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.experiment_id,
                    event.fault_class.value,
                    event.target_type.value,
                    event.target_id,
                    json.dumps(event.params, sort_keys=True),
                    event.t_inject_ns,
                    event.t_clear_ns,
                    int(event.cleaned_up),
                    event.notes,
                ),
            )

    def record_fault_clear(
        self,
        event_id: str,
        t_clear_ns: int,
        cleaned_up: bool = True,
        notes: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE ground_truth_events
                SET t_clear_ns = ?, cleaned_up = ?, notes = CASE WHEN ? != '' THEN ? ELSE notes END
                WHERE event_id = ?
                """,
                (t_clear_ns, int(cleaned_up), notes, notes, event_id),
            )

    def list_events(self, experiment_id: str) -> list[GroundTruthEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM ground_truth_events
                WHERE experiment_id = ?
                ORDER BY t_inject_ns ASC
                """,
                (experiment_id,),
            ).fetchall()
        return [
            GroundTruthEvent(
                event_id=row["event_id"],
                experiment_id=row["experiment_id"],
                fault_class=FaultClass(row["fault_class"]),
                target_type=TargetType(row["target_type"]),
                target_id=row["target_id"],
                params=json.loads(row["params_json"]),
                t_inject_ns=row["t_inject_ns"],
                t_clear_ns=row["t_clear_ns"],
                cleaned_up=bool(row["cleaned_up"]),
                notes=row["notes"],
            )
            for row in rows
        ]
