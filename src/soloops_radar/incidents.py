"""Incident state machine and its SQLite store.

One incident row is one outage episode. A failure after recovery opens a new episode
with the same incident_key and the next episode_number.
"""

import json
import sqlite3
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Self

from soloops_radar.checkers.base import CheckResult, Evidence
from soloops_radar.checkers.ownership import OWNERSHIP_CHECK_ID
from soloops_radar.checkers.sqlite_ro import connect_read_only
from soloops_radar.checkers.workflows import WORKFLOW_CHECK_ID
from soloops_radar.clock import format_utc, parse_utc
from soloops_radar.contract import GitHubActions, Project
from soloops_radar.github_actions import WorkflowRun

# Forward-only: append new migrations, never edit released ones.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE check_runs (
            id INTEGER PRIMARY KEY,
            run_number INTEGER NOT NULL,
            project_id TEXT NOT NULL,
            project_name TEXT NOT NULL,
            check_id TEXT NOT NULL,
            entity TEXT NOT NULL,
            incident_key TEXT NOT NULL,
            kind TEXT NOT NULL,
            ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
            checked_utc TEXT NOT NULL,
            last_run_utc TEXT,
            last_useful_data_utc TEXT,
            summary TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            UNIQUE (project_id, run_number, incident_key)
        )
        """,
        """
        CREATE TABLE incidents (
            incident_id TEXT NOT NULL PRIMARY KEY,
            incident_key TEXT NOT NULL,
            episode_number INTEGER NOT NULL CHECK (episode_number >= 1),
            project_id TEXT NOT NULL,
            check_id TEXT NOT NULL,
            entity TEXT NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('open', 'recovered')),
            opened_utc TEXT NOT NULL,
            last_seen_utc TEXT NOT NULL,
            recovered_utc TEXT,
            summary TEXT NOT NULL,
            evidence_json TEXT NOT NULL,
            UNIQUE (incident_key, episode_number),
            CHECK ((status = 'recovered') = (recovered_utc IS NOT NULL))
        )
        """,
        """
        CREATE UNIQUE INDEX one_open_incident_per_key
            ON incidents (incident_key) WHERE status = 'open'
        """,
        """
        CREATE TABLE incident_events (
            id INTEGER PRIMARY KEY,
            incident_id TEXT NOT NULL REFERENCES incidents (incident_id),
            event_type TEXT NOT NULL CHECK (event_type IN ('opened', 'reopened', 'recovered')),
            occurred_utc TEXT NOT NULL,
            summary TEXT NOT NULL,
            evidence_json TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE notification_outbox (
            id INTEGER PRIMARY KEY,
            incident_id TEXT NOT NULL REFERENCES incidents (incident_id),
            notification_type TEXT NOT NULL
                CHECK (notification_type IN ('incident_opened', 'incident_recovered')),
            payload_json TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            delivered_utc TEXT,
            UNIQUE (incident_id, notification_type)
        )
        """,
    ),
    (
        """
        CREATE TABLE workflow_runs (
            project_id TEXT NOT NULL,
            project_name TEXT NOT NULL,
            repo TEXT NOT NULL,
            workflow TEXT NOT NULL,
            run_id INTEGER NOT NULL,
            run_attempt INTEGER NOT NULL,
            event TEXT NOT NULL,
            branch TEXT,
            status TEXT NOT NULL,
            conclusion TEXT,
            started_utc TEXT NOT NULL,
            finished_utc TEXT,
            imported_utc TEXT NOT NULL,
            PRIMARY KEY (project_id, workflow)
        )
        """,
    ),
    (
        "ALTER TABLE workflow_runs ADD COLUMN last_success_utc TEXT",
        "ALTER TABLE workflow_runs ADD COLUMN max_success_age_hours REAL",
    ),
)


class StateError(Exception):
    """The state database cannot be used. The message is ready to show to users."""


@dataclass(frozen=True, slots=True)
class RunOutcome:
    """Incident keys grouped by what the run did to them."""

    opened: list[str] = field(default_factory=list)
    reopened: list[str] = field(default_factory=list)
    ongoing: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    unevaluated: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CheckRun:
    project_id: str
    project_name: str
    check_id: str
    entity: str
    incident_key: str
    ok: bool
    checked_at: datetime
    last_run_at: datetime | None
    last_useful_data_at: datetime | None
    summary: str


@dataclass(frozen=True, slots=True)
class Incident:
    incident_id: str
    incident_key: str
    episode_number: int
    project_id: str
    kind: str
    status: str
    opened_at: datetime
    last_seen_at: datetime
    recovered_at: datetime | None
    summary: str
    evidence: Evidence


@dataclass(frozen=True, slots=True)
class IncidentEvent:
    incident_id: str
    incident_key: str
    episode_number: int
    project_id: str
    event_type: str
    occurred_at: datetime
    summary: str


@dataclass(frozen=True, slots=True)
class ImportedRun:
    project_id: str
    project_name: str
    imported_at: datetime
    run: WorkflowRun
    last_success_at: datetime | None
    max_success_age_hours: float | None


class IncidentStore:
    """Owns ``radar.db``. Use as a context manager so the connection is always closed."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection
        self._db.row_factory = sqlite3.Row

    @classmethod
    def open(cls, path: Path) -> Self:
        """Open for writing, creating or migrating the database when needed."""
        try:
            connection = sqlite3.connect(path, isolation_level=None, timeout=5)
        except sqlite3.Error as exc:
            raise StateError(f"{path}: {exc}") from exc
        store = cls(connection)
        try:
            store._prepare()
        except sqlite3.Error as exc:
            connection.close()
            raise StateError(f"{path}: {exc}") from exc
        except StateError as exc:
            connection.close()
            raise StateError(f"{path}: {exc}") from exc
        return store

    @classmethod
    def open_read_only(cls, path: Path) -> Self:
        """Open an existing, up-to-date database without changing it."""
        if not path.is_file():
            raise StateError(f"{path}: no such state database; run 'soloops check' first")
        try:
            connection = connect_read_only(path.resolve())
        except sqlite3.Error as exc:
            raise StateError(f"{path}: {exc}") from exc
        store = cls(connection)
        try:
            version = store._schema_version()
            if version < len(MIGRATIONS):
                raise StateError(
                    f"schema version {version} is outdated; run 'soloops check' to upgrade it"
                )
            if version > len(MIGRATIONS):
                raise StateError(f"schema version {version}, expected {len(MIGRATIONS)}")
        except (sqlite3.Error, StateError) as exc:
            connection.close()
            raise StateError(f"{path}: {exc}") from exc
        return store

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self._db.close()

    # Schema

    def _prepare(self) -> None:
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._schema_version()  # Rejects foreign databases before anything is written.
        mode = self._db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if mode != "wal":
            raise StateError(f"WAL mode is not available (journal mode is {mode})")
        with self._transaction():
            version = self._schema_version()
            if version > len(MIGRATIONS):
                raise StateError(
                    f"schema version {version} is newer than supported ({len(MIGRATIONS)})"
                )
            if version == 0:
                self._db.execute(
                    "CREATE TABLE schema_meta (key TEXT NOT NULL PRIMARY KEY, value TEXT NOT NULL)"
                )
            for migration in MIGRATIONS[version:]:
                for statement in migration:
                    self._db.execute(statement)
            self._db.execute(
                "INSERT INTO schema_meta VALUES ('schema_version', ?)"
                " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (str(len(MIGRATIONS)),),
            )

    def _schema_version(self) -> int:
        """Return 0 for an empty database."""
        tables = {row[0] for row in self._db.execute("SELECT name FROM sqlite_master")}
        if not tables:
            return 0
        if not {"schema_meta", "incidents", "notification_outbox"} <= tables:
            raise StateError("not a SoloOps Radar state database")
        row = self._db.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or not str(row[0]).isdecimal():
            raise StateError("schema version is missing or invalid")
        return int(row[0])

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        # IMMEDIATE takes the write lock before reading, so concurrent checks serialize.
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.rollback()
            raise
        self._db.commit()

    # State machine

    def record_run(
        self,
        project: Project,
        results: Sequence[CheckResult],
        now: datetime,
        *,
        monitored_workflows: Collection[str] | None = None,
    ) -> RunOutcome:
        """Store results and apply incident transitions in a single transaction.

        Workflow incidents are evaluated by ``record_workflow_runs``. Here they are only
        closed when ``monitored_workflows`` is given and no longer lists them.
        """
        outcome = RunOutcome()
        try:
            with self._transaction():
                self._insert_check_runs(project, results, now)
                still_open = self._open_incidents(project.id)
                self._apply(results, still_open, now, outcome)
                for key, incident in still_open.items():
                    if incident["check_id"] == WORKFLOW_CHECK_ID:
                        if (
                            monitored_workflows is not None
                            and incident["entity"] not in monitored_workflows
                        ):
                            self._unmonitor(incident, now, outcome)
                    elif incident["check_id"] == OWNERSHIP_CHECK_ID:
                        # The contract is the evidence: an undeclared resource has no owners.
                        self._recover(incident, "resource is no longer declared", {}, now)
                        outcome.recovered.append(key)
                    else:
                        # Without a new observation there is no proof of recovery.
                        outcome.unevaluated.append(key)
        except sqlite3.Error as exc:
            raise StateError(f"cannot record run: {exc}") from exc
        return outcome

    def _apply(
        self,
        results: Sequence[CheckResult],
        still_open: dict[str, sqlite3.Row],
        now: datetime,
        outcome: RunOutcome,
    ) -> None:
        """Apply one transition per result, removing evaluated keys from ``still_open``."""
        for result in results:
            current = still_open.pop(result.incident_key, None)
            if result.ok and current is not None:
                self._recover(current, result.summary, result.evidence, now)
                outcome.recovered.append(result.incident_key)
            elif not result.ok and current is not None:
                self._touch(current, result, now)
                outcome.ongoing.append(result.incident_key)
            elif not result.ok:
                episode = self._open_episode(result, now)
                (outcome.opened if episode == 1 else outcome.reopened).append(result.incident_key)

    def _unmonitor(self, incident: sqlite3.Row, now: datetime, outcome: RunOutcome) -> None:
        self._recover(incident, "workflow is no longer monitored", {}, now)
        outcome.recovered.append(incident["incident_key"])

    def _insert_check_runs(
        self, project: Project, results: Sequence[CheckResult], now: datetime
    ) -> None:
        run_number, latest = self._db.execute(
            "SELECT COALESCE(MAX(run_number), 0) + 1, MAX(checked_utc)"
            " FROM check_runs WHERE project_id = ?",
            (project.id,),
        ).fetchone()
        if latest is not None and format_utc(now) < latest:
            raise StateError(f"check time {format_utc(now)} is before the last run at {latest}")
        self._db.executemany(
            "INSERT INTO check_runs (run_number, project_id, project_name, check_id, entity,"
            " incident_key, kind, ok, checked_utc, last_run_utc, last_useful_data_utc, summary,"
            " evidence_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    run_number,
                    project.id,
                    project.name,
                    result.check_id,
                    result.entity,
                    result.incident_key,
                    result.kind,
                    int(result.ok),
                    format_utc(now),
                    format_utc(result.last_run_at) if result.last_run_at else None,
                    format_utc(result.last_useful_data_at) if result.last_useful_data_at else None,
                    result.summary,
                    json.dumps(result.evidence),
                )
                for result in results
            ],
        )

    def _open_incidents(self, project_id: str) -> dict[str, sqlite3.Row]:
        rows = self._db.execute(
            "SELECT * FROM incidents WHERE project_id = ? AND status = 'open'"
            " ORDER BY incident_key",
            (project_id,),
        )
        return {row["incident_key"]: row for row in rows}

    def _open_episode(self, result: CheckResult, now: datetime) -> int:
        episode = int(
            self._db.execute(
                "SELECT COALESCE(MAX(episode_number), 0) + 1 FROM incidents WHERE incident_key = ?",
                (result.incident_key,),
            ).fetchone()[0]
        )
        incident_id = f"{result.incident_key}#{episode}"
        moment = format_utc(now)
        self._db.execute(
            "INSERT INTO incidents (incident_id, incident_key, episode_number, project_id,"
            " check_id, entity, kind, status, opened_utc, last_seen_utc, summary, evidence_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)",
            (
                incident_id,
                result.incident_key,
                episode,
                result.project_id,
                result.check_id,
                result.entity,
                result.kind,
                moment,
                moment,
                result.summary,
                json.dumps(result.evidence),
            ),
        )
        event = "opened" if episode == 1 else "reopened"
        self._log(incident_id, event, "incident_opened", result.summary, result.evidence, now)
        return episode

    def _touch(self, incident: sqlite3.Row, result: CheckResult, now: datetime) -> None:
        self._db.execute(
            "UPDATE incidents SET last_seen_utc = ?, summary = ?, evidence_json = ?"
            " WHERE incident_id = ?",
            (
                format_utc(now),
                result.summary,
                json.dumps(result.evidence),
                incident["incident_id"],
            ),
        )

    def _recover(
        self, incident: sqlite3.Row, summary: str, evidence: Evidence, now: datetime
    ) -> None:
        # The incident keeps its failure evidence; recovery evidence goes to the event.
        self._db.execute(
            "UPDATE incidents SET status = 'recovered', recovered_utc = ? WHERE incident_id = ?",
            (format_utc(now), incident["incident_id"]),
        )
        self._log(
            incident["incident_id"], "recovered", "incident_recovered", summary, evidence, now
        )

    def _log(
        self,
        incident_id: str,
        event_type: str,
        notification_type: str,
        summary: str,
        evidence: Evidence,
        now: datetime,
    ) -> None:
        moment = format_utc(now)
        evidence_json = json.dumps(evidence)
        self._db.execute(
            "INSERT INTO incident_events"
            " (incident_id, event_type, occurred_utc, summary, evidence_json)"
            " VALUES (?, ?, ?, ?, ?)",
            (incident_id, event_type, moment, summary, evidence_json),
        )
        payload = {
            "incident_id": incident_id,
            "event": event_type,
            "occurred_utc": moment,
            "summary": summary,
            "evidence": evidence,
        }
        self._db.execute(
            "INSERT INTO notification_outbox"
            " (incident_id, notification_type, payload_json, created_utc) VALUES (?, ?, ?, ?)",
            (incident_id, notification_type, json.dumps(payload), moment),
        )

    # Workflow runs

    def record_workflow_runs(
        self,
        project: Project,
        source: GitHubActions,
        runs: Sequence[WorkflowRun],
        now: datetime,
        *,
        results: Sequence[CheckResult] = (),
        successes: Mapping[str, datetime] | None = None,
        never_run: Collection[str] = (),
    ) -> RunOutcome:
        """Keep the latest known run of every declared workflow and update its incidents.

        A declared workflow with neither a run nor a result could not be read, so its
        stored run and its incident are left as they are.
        """
        outcome = RunOutcome()
        successes = successes or {}
        monitored = source.workflows if source.max_success_age_hours is not None else []
        try:
            with self._transaction():
                stored = self._db.execute(
                    "SELECT repo, workflow FROM workflow_runs WHERE project_id = ?", (project.id,)
                ).fetchall()
                self._db.executemany(
                    "DELETE FROM workflow_runs WHERE project_id = ? AND workflow = ?",
                    [
                        (project.id, row["workflow"])
                        for row in stored
                        if row["repo"] != source.repo
                        or row["workflow"] not in source.workflows
                        or row["workflow"] in never_run
                    ],
                )
                self._db.executemany(
                    "INSERT OR REPLACE INTO workflow_runs (project_id, project_name, repo,"
                    " workflow, run_id, run_attempt, event, branch, status, conclusion,"
                    " started_utc, finished_utc, imported_utc, last_success_utc,"
                    " max_success_age_hours)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            project.id,
                            project.name,
                            run.repo,
                            run.workflow,
                            run.run_id,
                            run.run_attempt,
                            run.event,
                            run.branch,
                            run.status,
                            run.conclusion,
                            format_utc(run.started_at),
                            format_utc(run.finished_at) if run.finished_at else None,
                            format_utc(now),
                            format_utc(successes[run.workflow])
                            if run.workflow in successes
                            else None,
                            source.max_success_age_hours,
                        )
                        for run in runs
                    ],
                )
                still_open = {
                    key: incident
                    for key, incident in self._open_incidents(project.id).items()
                    if incident["check_id"] == WORKFLOW_CHECK_ID
                }
                self._apply(results, still_open, now, outcome)
                for key, incident in still_open.items():
                    if incident["entity"] not in monitored:
                        self._unmonitor(incident, now, outcome)
                    else:
                        outcome.unevaluated.append(key)
        except sqlite3.Error as exc:
            raise StateError(f"cannot record workflow runs: {exc}") from exc
        return outcome

    # Queries

    def workflow_runs(self) -> list[ImportedRun]:
        rows = self._db.execute("SELECT * FROM workflow_runs ORDER BY project_id, workflow")
        return [
            ImportedRun(
                project_id=row["project_id"],
                project_name=row["project_name"],
                imported_at=parse_utc(row["imported_utc"]),
                run=WorkflowRun(
                    repo=row["repo"],
                    workflow=row["workflow"],
                    run_id=row["run_id"],
                    run_attempt=row["run_attempt"],
                    event=row["event"],
                    branch=row["branch"],
                    status=row["status"],
                    conclusion=row["conclusion"],
                    started_at=parse_utc(row["started_utc"]),
                    finished_at=_optional_utc(row["finished_utc"]),
                ),
                last_success_at=_optional_utc(row["last_success_utc"]),
                max_success_age_hours=row["max_success_age_hours"],
            )
            for row in rows
        ]

    def latest_check_runs(self) -> list[CheckRun]:
        """Results of the most recent run of every project, in contract order."""
        rows = self._db.execute(
            "SELECT * FROM check_runs AS c WHERE run_number ="
            " (SELECT MAX(run_number) FROM check_runs WHERE project_id = c.project_id)"
            " ORDER BY project_id, id"
        )
        return [
            CheckRun(
                project_id=row["project_id"],
                project_name=row["project_name"],
                check_id=row["check_id"],
                entity=row["entity"],
                incident_key=row["incident_key"],
                ok=bool(row["ok"]),
                checked_at=parse_utc(row["checked_utc"]),
                last_run_at=_optional_utc(row["last_run_utc"]),
                last_useful_data_at=_optional_utc(row["last_useful_data_utc"]),
                summary=row["summary"],
            )
            for row in rows
        ]

    def incidents(self) -> list[Incident]:
        rows = self._db.execute("SELECT * FROM incidents ORDER BY opened_utc DESC, incident_id")
        return [
            Incident(
                incident_id=row["incident_id"],
                incident_key=row["incident_key"],
                episode_number=row["episode_number"],
                project_id=row["project_id"],
                kind=row["kind"],
                status=row["status"],
                opened_at=parse_utc(row["opened_utc"]),
                last_seen_at=parse_utc(row["last_seen_utc"]),
                recovered_at=_optional_utc(row["recovered_utc"]),
                summary=row["summary"],
                evidence=json.loads(row["evidence_json"]),
            )
            for row in rows
        ]

    def events(self) -> list[IncidentEvent]:
        """All events, newest first."""
        rows = self._db.execute(
            "SELECT e.*, i.incident_key, i.episode_number, i.project_id"
            " FROM incident_events AS e JOIN incidents AS i USING (incident_id)"
            " ORDER BY e.occurred_utc DESC, e.id DESC"
        )
        return [
            IncidentEvent(
                incident_id=row["incident_id"],
                incident_key=row["incident_key"],
                episode_number=row["episode_number"],
                project_id=row["project_id"],
                event_type=row["event_type"],
                occurred_at=parse_utc(row["occurred_utc"]),
                summary=row["summary"],
            )
            for row in rows
        ]

    def pending_notifications(self) -> list[tuple[str, str]]:
        """Undelivered (incident_id, notification_type) pairs, oldest first."""
        rows = self._db.execute(
            "SELECT incident_id, notification_type FROM notification_outbox"
            " WHERE delivered_utc IS NULL ORDER BY id"
        )
        return [(row["incident_id"], row["notification_type"]) for row in rows]


def _optional_utc(value: str | None) -> datetime | None:
    return parse_utc(value) if value is not None else None
