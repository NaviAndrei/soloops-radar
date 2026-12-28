import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from soloops_radar.checkers.base import CheckResult
from soloops_radar.checkers.sqlite_ro import check_sqlite, connect_read_only
from soloops_radar.contract import SqliteFreshnessCheck

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def create(path: Path, rows: list[tuple[object, ...]], *, wal: bool = False) -> None:
    with closing(sqlite3.connect(path)) as connection:
        if wal:
            connection.execute("PRAGMA journal_mode=WAL")
        # No declared types, so values keep the type they were inserted with.
        connection.execute("CREATE TABLE prices (seen_at, store, price)")
        connection.executemany("INSERT INTO prices VALUES (?, ?, ?)", rows)
        connection.commit()


def run(tmp_path: Path, **options: Any) -> dict[str, CheckResult]:
    settings: dict[str, Any] = {
        "id": "prices",
        "kind": "sqlite_freshness",
        "path": "prices.db",
        "table": "prices",
        "timestamp_field": "seen_at",
        "max_age_hours": 24,
        **options,
    }
    check = SqliteFreshnessCheck.model_validate(settings)
    return {result.entity: result for result in check_sqlite("demo", check, tmp_path, NOW)}


def test_freshness_per_entity_with_positive_filter(tmp_path: Path) -> None:
    create(
        tmp_path / "prices.db",
        [
            ("2026-11-18T12:00:00Z", "emag", 99.5),
            ("2026-11-27T10:00:00Z", "emag", 0),
            ("2026-11-27 11:00:00", "flanco", 10),
        ],
    )
    results = run(tmp_path, entity_field="store", where_positive_column="price")
    assert not results["emag"].ok
    assert results["emag"].last_useful_data_at == NOW - timedelta(days=9)
    assert results["emag"].last_run_at == NOW - timedelta(hours=2)
    assert results["flanco"].ok


def test_text_is_not_a_positive_number(tmp_path: Path) -> None:
    create(tmp_path / "prices.db", [("2026-11-27T11:00:00Z", "emag", "n/a")])
    assert not run(tmp_path, where_positive_column="price")["@all"].ok


def test_mixed_offsets_are_compared_as_instants(tmp_path: Path) -> None:
    create(
        tmp_path / "prices.db",
        [("2026-11-27T11:30:00+05:00", "a", 1), ("2026-11-27T10:00:00Z", "a", 1)],
    )
    assert run(tmp_path)["@all"].last_useful_data_at == NOW - timedelta(hours=2)


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"path": "missing.db"}, "No such file"),
        ({"table": "nope"}, "no such table: nope"),
        ({"timestamp_field": "nope"}, "no such column: prices.nope"),
        ({"where_positive_column": "nope"}, "no such column: prices.nope"),
    ],
)
def test_wrong_target_is_reported(tmp_path: Path, options: dict[str, Any], reason: str) -> None:
    create(tmp_path / "prices.db", [("2026-11-27T11:00:00Z", "a", 1)])
    results = run(tmp_path, **options)
    assert list(results) == ["@source"]
    assert reason in results["@source"].summary
    assert not (tmp_path / "missing.db").exists()


def test_corrupt_database_is_reported(tmp_path: Path) -> None:
    (tmp_path / "prices.db").write_bytes(b"not a database" * 100)
    assert not run(tmp_path)["@source"].ok


def test_connection_rejects_writes(tmp_path: Path) -> None:
    path = tmp_path / "space #1 %20.db"
    create(path, [])
    with (
        closing(connect_read_only(path)) as connection,
        pytest.raises(sqlite3.OperationalError, match="readonly"),
    ):
        connection.execute("DELETE FROM prices")


@pytest.mark.parametrize("wal", [False, True])
def test_monitored_database_is_unchanged(tmp_path: Path, wal: bool) -> None:
    path = tmp_path / "prices.db"
    create(path, [("2026-11-27T11:00:00Z", "a", 1)], wal=wal)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    assert run(tmp_path)["@all"].ok
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_reads_uncheckpointed_wal_rows_while_writer_is_open(tmp_path: Path) -> None:
    path = tmp_path / "prices.db"
    create(path, [], wal=True)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("INSERT INTO prices VALUES ('2026-11-27T11:00:00Z', 'a', 1)")
        writer.commit()
        assert run(tmp_path)["@all"].ok
