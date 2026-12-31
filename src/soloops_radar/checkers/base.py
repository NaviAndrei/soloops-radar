"""Shared result type and the freshness rules used by every data source."""

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from soloops_radar.clock import format_age, format_utc, parse_utc
from soloops_radar.contract import FreshnessCheck

type IncidentKind = Literal[
    "stale_output", "source_unavailable", "dual_owner_conflict", "workflow_stale"
]
type EvidenceValue = str | int | float | bool | list[str] | None
type Evidence = dict[str, EvidenceValue]

WHOLE_SOURCE = "@all"
SOURCE_HEALTH = "@source"
FUTURE_TOLERANCE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class CheckResult:
    project_id: str
    check_id: str
    entity: str
    kind: IncidentKind
    ok: bool
    summary: str
    evidence: Evidence = field(default_factory=dict)
    last_run_at: datetime | None = None
    last_useful_data_at: datetime | None = None

    @property
    def incident_key(self) -> str:
        return f"{self.project_id}:{self.check_id}:{self.entity}"


@dataclass(frozen=True, slots=True)
class Observation:
    """Raw values of one record, before any validation."""

    timestamp: object
    entity: object = None
    quantity: object = None
    line: int | None = None


@dataclass(slots=True)
class _EntityState:
    last_run_at: datetime | None = None
    last_quantity: object = None
    last_run_line: int | None = None
    last_useful_data_at: datetime | None = None
    last_useful_line: int | None = None


class SourceUnavailable(Exception):
    """The monitored source cannot be read, so freshness is unknown."""


def source_failure(
    project_id: str, check: FreshnessCheck, path: Path, reason: str, evidence: Evidence
) -> CheckResult:
    return CheckResult(
        project_id=project_id,
        check_id=check.id,
        entity=SOURCE_HEALTH,
        kind="source_unavailable",
        ok=False,
        summary=f"source unavailable: {reason}",
        evidence={"path": str(path), "reason": reason, **evidence},
    )


def evaluate_freshness(
    *,
    project_id: str,
    check: FreshnessCheck,
    path: Path,
    observations: Iterable[Observation],
    by_entity: bool,
    quantity_name: str | None,
    now: datetime,
) -> list[CheckResult]:
    """Evaluate one source, consuming ``observations`` once.

    When ``observations`` raises SourceUnavailable, only the source-level result is
    returned: an unreadable source says nothing about individual entities.
    """
    states: dict[str, _EntityState] = {}
    ignored = 0
    try:
        for item in observations:
            entity = _entity_name(item.entity) if by_entity else WHOLE_SOURCE
            moment = _timestamp(item.timestamp)
            # A far-future timestamp would otherwise hide staleness until that date.
            if entity is None or moment is None or moment > now + FUTURE_TOLERANCE:
                ignored += 1
                continue
            useful = quantity_name is None or _is_positive(item.quantity)
            _record(states.setdefault(entity, _EntityState()), item, moment, useful)
    except SourceUnavailable as exc:
        return [source_failure(project_id, check, path, str(exc), {})]

    if check.expected_entities is not None:
        entities = check.expected_entities
    elif by_entity:
        entities = sorted(states)
    else:
        entities = [WHOLE_SOURCE]
    if not entities:
        reason = f"no valid records found ({ignored} ignored)"
        return [source_failure(project_id, check, path, reason, {"ignored_records": ignored})]

    results = [
        CheckResult(
            project_id=project_id,
            check_id=check.id,
            entity=SOURCE_HEALTH,
            kind="source_unavailable",
            ok=True,
            summary="source readable",
            evidence={"path": str(path), "ignored_records": ignored},
        )
    ]
    for entity in entities:
        state = states.get(entity, _EntityState())
        results.append(
            _entity_result(project_id, check, path, entity, state, quantity_name, ignored, now)
        )
    return results


def _record(state: _EntityState, item: Observation, moment: datetime, useful: bool) -> None:
    # ">=" keeps the later record when two share a timestamp.
    if state.last_run_at is None or moment >= state.last_run_at:
        state.last_run_at = moment
        state.last_quantity = item.quantity
        state.last_run_line = item.line
    if useful and (state.last_useful_data_at is None or moment >= state.last_useful_data_at):
        state.last_useful_data_at = moment
        state.last_useful_line = item.line


def _entity_result(
    project_id: str,
    check: FreshnessCheck,
    path: Path,
    entity: str,
    state: _EntityState,
    quantity_name: str | None,
    ignored: int,
    now: datetime,
) -> CheckResult:
    useful_at, run_at = state.last_useful_data_at, state.last_run_at
    ok = useful_at is not None and (now - useful_at).total_seconds() <= check.max_age_hours * 3600

    label = "source" if entity == WHOLE_SOURCE else entity
    if useful_at is None:
        summary = f"{label}: no useful record found"
    else:
        summary = f"{label}: last useful record {format_age(useful_at, now)}"
    if not ok:
        summary += f" (limit {check.max_age_hours:g}h)"
        if run_at is not None:
            summary += f", latest run {format_age(run_at, now)}"
            if quantity_name is not None:
                summary += f" had {quantity_name}={_plain(state.last_quantity)}"

    evidence: Evidence = {
        "path": str(path),
        "max_age_hours": check.max_age_hours,
        "last_run_at": format_utc(run_at) if run_at else None,
        "last_useful_data_at": format_utc(useful_at) if useful_at else None,
        "ignored_records": ignored,
    }
    if quantity_name is not None:
        evidence[f"latest_{quantity_name}"] = _plain(state.last_quantity)
    if state.last_run_line is not None:
        evidence["last_run_line"] = state.last_run_line
    if state.last_useful_line is not None:
        evidence["last_useful_line"] = state.last_useful_line
    return CheckResult(
        project_id=project_id,
        check_id=check.id,
        entity=entity,
        kind="stale_output",
        ok=ok,
        summary=summary,
        evidence=evidence,
        last_run_at=run_at,
        last_useful_data_at=useful_at,
    )


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_utc(value)
    except ValueError:
        return None


def _entity_name(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    name = str(value).strip()
    # "@" is reserved for the built-in entities.
    return name if name and not name.startswith("@") else None


def _is_positive(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return value > 0 and (isinstance(value, int) or math.isfinite(value))


def _plain(value: object) -> EvidenceValue:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is None or isinstance(value, bool | int | float):
        return value
    return str(value)[:200]
