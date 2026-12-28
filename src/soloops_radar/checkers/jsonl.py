"""Freshness checks for JSON Lines files."""

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from soloops_radar.checkers.base import (
    CheckResult,
    Observation,
    SourceUnavailable,
    evaluate_freshness,
)
from soloops_radar.contract import JsonlFreshnessCheck


def check_jsonl(
    project_id: str, check: JsonlFreshnessCheck, base_dir: Path, now: datetime
) -> list[CheckResult]:
    path = check.resolve_path(base_dir)
    return evaluate_freshness(
        project_id=project_id,
        check=check,
        path=path,
        observations=_read(path, check),
        by_entity=check.entity_field is not None,
        quantity_name=check.filter_positive_field,
        now=now,
    )


def _read(path: Path, check: JsonlFreshnessCheck) -> Iterator[Observation]:
    try:
        with path.open(encoding="utf-8-sig", errors="replace") as stream:
            for number, line in enumerate(stream, start=1):
                if line.strip():
                    yield _parse(line, number, check)
    except OSError as exc:
        raise SourceUnavailable(exc.strerror or type(exc).__name__) from exc


def _parse(line: str, number: int, check: JsonlFreshnessCheck) -> Observation:
    """Malformed lines become empty observations, which are counted as ignored."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        record = None
    if not isinstance(record, dict):
        return Observation(timestamp=None, line=number)
    return Observation(
        timestamp=record.get(check.timestamp_field),
        entity=record.get(check.entity_field) if check.entity_field else None,
        quantity=record.get(check.filter_positive_field) if check.filter_positive_field else None,
        line=number,
    )
