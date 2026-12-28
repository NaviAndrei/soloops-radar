"""Freshness checks for SQLite tables, always opened read-only."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime
from pathlib import Path

from soloops_radar.checkers.base import (
    CheckResult,
    Observation,
    SourceUnavailable,
    evaluate_freshness,
)
from soloops_radar.contract import SqliteFreshnessCheck


def connect_read_only(path: Path) -> sqlite3.Connection:
    """Open an existing database with ``mode=ro``; never creates the file."""
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=5)
    # Undecodable text must not abort a whole check.
    connection.text_factory = lambda raw: raw.decode("utf-8", errors="replace")
    return connection


def check_sqlite(
    project_id: str, check: SqliteFreshnessCheck, base_dir: Path, now: datetime
) -> list[CheckResult]:
    path = check.resolve_path(base_dir)
    return evaluate_freshness(
        project_id=project_id,
        check=check,
        path=path,
        observations=_read(path, check),
        by_entity=check.entity_field is not None,
        quantity_name=check.where_positive_column,
        now=now,
    )


def _read(path: Path, check: SqliteFreshnessCheck) -> Iterator[Observation]:
    if not path.is_file():
        raise SourceUnavailable("No such file")
    try:
        with closing(connect_read_only(path)) as connection:
            _require_columns(connection, check)
            # Rows are compared in Python: MAX() on text misorders mixed ISO-8601 formats,
            # and SQLite considers any text greater than 0.
            columns = [check.timestamp_field, check.entity_field, check.where_positive_column]
            selected = ", ".join(f'"{name}"' if name else "NULL" for name in columns)
            for timestamp, entity, quantity in connection.execute(
                f'SELECT {selected} FROM "{check.table}"'
            ):
                yield Observation(timestamp=timestamp, entity=entity, quantity=quantity)
    except sqlite3.Error as exc:
        raise SourceUnavailable(str(exc)) from exc


def _require_columns(connection: sqlite3.Connection, check: SqliteFreshnessCheck) -> None:
    """Fail on unknown names, which SQLite would read as string literals when quoted."""
    rows = connection.execute("SELECT name FROM pragma_table_xinfo(?)", (check.table,))
    available = {str(name).lower() for (name,) in rows}
    if not available:
        raise SourceUnavailable(f"no such table: {check.table}")
    for name in (check.timestamp_field, check.entity_field, check.where_positive_column):
        if name is not None and name.lower() not in available:
            raise SourceUnavailable(f"no such column: {check.table}.{name}")
