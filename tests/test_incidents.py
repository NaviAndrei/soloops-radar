import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from soloops_radar.checkers.base import CheckResult
from soloops_radar.contract import Project
from soloops_radar.incidents import IncidentStore, StateError

START = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
PROJECT = Project(id="demo", name="Demo")
KEY = "demo:runs:emag"


def result(
    ok: bool, *, entity: str = "emag", summary: str = "s", check: str = "runs"
) -> CheckResult:
    return CheckResult(
        project_id="demo",
        check_id=check,
        entity=entity,
        kind="stale_output",
        ok=ok,
        summary=summary,
        evidence={"note": summary},
    )


def at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "radar.db"


@pytest.fixture
def store(db: Path) -> Iterator[IncidentStore]:
    with IncidentStore.open(db) as opened:
        yield opened


def test_passing_check_creates_nothing(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(True)], at(0))
    assert store.incidents() == []
    assert store.pending_notifications() == []


def test_repeated_failure_notifies_once_even_when_text_changes(store: IncidentStore) -> None:
    assert store.record_run(PROJECT, [result(False, summary="9d ago")], at(0)).opened == [KEY]
    assert store.record_run(PROJECT, [result(False, summary="10d ago")], at(24)).ongoing == [KEY]

    [incident] = store.incidents()
    assert incident.opened_at == at(0)
    assert incident.last_seen_at == at(24)
    assert incident.summary == "10d ago"
    assert incident.evidence == {"note": "10d ago"}
    assert store.pending_notifications() == [(f"{KEY}#1", "incident_opened")]


def test_fail_recover_fail_again_opens_a_new_episode(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(False)], at(0))
    assert store.record_run(PROJECT, [result(True)], at(1)).recovered == [KEY]
    store.record_run(PROJECT, [result(True)], at(2))
    assert store.record_run(PROJECT, [result(False)], at(3)).reopened == [KEY]
    store.record_run(PROJECT, [result(False)], at(4))

    second, first = store.incidents()
    assert (first.incident_id, first.episode_number, first.status) == (f"{KEY}#1", 1, "recovered")
    assert first.recovered_at == at(1)
    assert (second.incident_id, second.episode_number, second.status) == (f"{KEY}#2", 2, "open")
    assert second.recovered_at is None
    assert [(event.event_type, event.occurred_at) for event in reversed(store.events())] == [
        ("opened", at(0)),
        ("recovered", at(1)),
        ("reopened", at(3)),
    ]
    assert store.pending_notifications() == [
        (f"{KEY}#1", "incident_opened"),
        (f"{KEY}#1", "incident_recovered"),
        (f"{KEY}#2", "incident_opened"),
    ]


def test_identical_text_on_different_entities_is_two_incidents(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(False), result(False, entity="flanco")], at(0))
    assert len(store.incidents()) == 2
    assert len(store.pending_notifications()) == 2


def test_state_survives_reopening_the_database(db: Path) -> None:
    for hour in range(3):
        with IncidentStore.open(db) as store:
            store.record_run(PROJECT, [result(False)], at(hour))
    with IncidentStore.open_read_only(db) as store:
        assert len(store.incidents()) == 1
        assert len(store.pending_notifications()) == 1


def test_unevaluated_incident_stays_open(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(False)], at(0))
    outcome = store.record_run(PROJECT, [result(True, entity="flanco")], at(1))
    assert outcome.unevaluated == [KEY]
    assert store.incidents()[0].status == "open"


def test_undeclared_ownership_conflict_recovers(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(False, check="@ownership", entity="job:x")], at(0))
    assert store.record_run(PROJECT, [], at(1)).recovered == ["demo:@ownership:job:x"]


def test_projects_do_not_affect_each_other(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(False)], at(5))
    outcome = store.record_run(Project(id="other", name="Other"), [], at(1))
    assert outcome.unevaluated == []


def test_time_cannot_go_backwards_and_nothing_is_written(store: IncidentStore) -> None:
    store.record_run(PROJECT, [result(True)], at(1))
    with pytest.raises(StateError, match="before the last run"):
        store.record_run(PROJECT, [result(False)], at(0))
    assert store.incidents() == []


def test_failed_run_is_rolled_back(store: IncidentStore) -> None:
    with pytest.raises(StateError):
        store.record_run(PROJECT, [result(False), result(False)], at(0))
    assert store.incidents() == []
    assert store.latest_check_runs() == []


def test_database_settings_and_tables(store: IncidentStore, db: Path) -> None:
    pragmas = {
        name: store._db.execute(f"PRAGMA {name}").fetchone()[0]
        for name in ("journal_mode", "foreign_keys", "busy_timeout")
    }
    assert pragmas == {"journal_mode": "wal", "foreign_keys": 1, "busy_timeout": 5000}
    tables = {
        row[0] for row in store._db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert tables == {
        "schema_meta",
        "workflow_runs",
        "check_runs",
        "incidents",
        "incident_events",
        "notification_outbox",
    }


def test_foreign_database_is_refused_untouched(db: Path) -> None:
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("CREATE TABLE prices (x)")
    before = db.read_bytes()
    with pytest.raises(StateError, match="not a SoloOps Radar"):
        IncidentStore.open(db)
    assert db.read_bytes() == before


def test_newer_schema_is_refused(db: Path) -> None:
    with IncidentStore.open(db) as store:
        store._db.execute("UPDATE schema_meta SET value = '99'")
    with pytest.raises(StateError, match="newer than supported"):
        IncidentStore.open(db)
