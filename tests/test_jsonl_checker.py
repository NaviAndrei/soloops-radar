import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from soloops_radar.checkers.base import CheckResult
from soloops_radar.checkers.jsonl import check_jsonl
from soloops_radar.contract import JsonlFreshnessCheck

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def ago(**delta: float) -> str:
    return (NOW - timedelta(**delta)).isoformat()


def run(
    tmp_path: Path, records: list[dict[str, Any]] | str | None, **options: Any
) -> dict[str, CheckResult]:
    if records is not None:
        text = records if isinstance(records, str) else "\n".join(map(json.dumps, records))
        (tmp_path / "runs.jsonl").write_text(text, encoding="utf-8")
    settings: dict[str, Any] = {
        "id": "runs",
        "kind": "jsonl_freshness",
        "path": "runs.jsonl",
        "timestamp_field": "ts",
        "max_age_hours": 24,
        **options,
    }
    check = JsonlFreshnessCheck.model_validate(settings)
    return {result.entity: result for result in check_jsonl("demo", check, tmp_path, NOW)}


PER_STORE = {"entity_field": "store", "filter_positive_field": "products_parsed"}


def test_recent_run_without_output_is_stale(tmp_path: Path) -> None:
    results = run(
        tmp_path,
        [
            {"ts": ago(days=9), "store": "emag", "products_parsed": 40},
            {"ts": ago(hours=2), "store": "emag", "products_parsed": 0},
            {"ts": ago(hours=2), "store": "flanco", "products_parsed": 12},
        ],
        **PER_STORE,
    )
    emag = results["emag"]
    assert not emag.ok
    assert emag.kind == "stale_output"
    assert emag.incident_key == "demo:runs:emag"
    assert emag.last_run_at == NOW - timedelta(hours=2)
    assert emag.last_useful_data_at == NOW - timedelta(days=9)
    assert emag.summary == (
        "emag: last useful record 9d ago (limit 24h), latest run 2h ago had products_parsed=0"
    )
    assert emag.evidence["last_useful_line"] == 1
    assert emag.evidence["last_run_line"] == 2
    assert results["flanco"].ok


def test_expected_entity_that_never_appears_is_stale(tmp_path: Path) -> None:
    results = run(
        tmp_path,
        [{"ts": ago(hours=1), "store": "flanco", "products_parsed": 3}],
        **PER_STORE,
        expected_entities=["emag", "flanco"],
    )
    assert not results["emag"].ok
    assert results["emag"].summary == "emag: no useful record found (limit 24h)"
    assert results["flanco"].ok


@pytest.mark.parametrize(("age_seconds", "ok"), [(86400, True), (86401, False)])
def test_age_limit_is_inclusive(tmp_path: Path, age_seconds: int, ok: bool) -> None:
    assert run(tmp_path, [{"ts": ago(seconds=age_seconds)}])["@all"].ok is ok


def test_order_and_offsets_do_not_matter(tmp_path: Path) -> None:
    results = run(
        tmp_path,
        [{"ts": "2026-11-27T13:00:00+02:00"}, {"ts": "2026-11-27T10:30:00Z"}],
    )
    assert results["@all"].last_useful_data_at == datetime(2026, 11, 27, 11, 0, tzinfo=UTC)


def test_naive_timestamps_are_utc(tmp_path: Path) -> None:
    results = run(tmp_path, [{"ts": "2026-11-27 11:00:00"}])
    assert results["@all"].last_useful_data_at == NOW - timedelta(hours=1)


@pytest.mark.parametrize("quantity", [0, -1, None, True, "12", float("nan"), float("inf")])
def test_only_finite_positive_numbers_are_useful(tmp_path: Path, quantity: object) -> None:
    results = run(tmp_path, [{"ts": ago(hours=1), "n": quantity}], filter_positive_field="n")
    assert not results["@all"].ok
    assert results["@all"].last_run_at == NOW - timedelta(hours=1)


def test_bad_lines_are_counted_not_fatal(tmp_path: Path) -> None:
    good = json.dumps({"ts": ago(hours=1)})
    text = f'\ufeff{good}\n\n[1]\n{{"ts": 5}}\n{{"ts": "0001-01-01T00:00:00+14:00"}}\n{{"ts": "20'
    results = run(tmp_path, text)
    assert results["@all"].ok
    assert results["@source"].ok
    assert results["@source"].evidence["ignored_records"] == 4


def test_future_records_do_not_hide_staleness(tmp_path: Path) -> None:
    results = run(tmp_path, [{"ts": ago(days=3)}, {"ts": ago(days=-30)}])
    assert not results["@all"].ok
    assert results["@all"].last_run_at == NOW - timedelta(days=3)


def test_missing_file_reports_only_the_source(tmp_path: Path) -> None:
    results = run(tmp_path, None, **PER_STORE, expected_entities=["emag", "flanco"])
    assert list(results) == ["@source"]
    assert results["@source"].kind == "source_unavailable"
    assert not results["@source"].ok


def test_empty_file_with_discovered_entities_is_not_silent(tmp_path: Path) -> None:
    results = run(tmp_path, "", **PER_STORE)
    assert not results["@source"].ok
    assert "no valid records" in results["@source"].summary


def test_reserved_entity_names_in_data_are_ignored(tmp_path: Path) -> None:
    results = run(
        tmp_path,
        [{"ts": ago(hours=1), "store": "@source"}, {"ts": ago(hours=1), "store": "ok"}],
        entity_field="store",
    )
    assert sorted(results) == ["@source", "ok"]
    assert results["@source"].evidence["ignored_records"] == 1
