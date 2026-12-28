from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from soloops_radar.contract import ContractError, SqliteFreshnessCheck, load_contract

EXAMPLE = Path(__file__).parents[1] / "examples" / "bf-price-monitor.ops-contract.yaml"


def base_contract() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "project": {"id": "demo", "name": "Demo"},
        "runtimes": [{"id": "gha", "type": "github_actions", "active": True}],
        "checks": [
            {
                "id": "runs",
                "kind": "jsonl_freshness",
                "path": "runs.jsonl",
                "timestamp_field": "ts",
                "max_age_hours": 24,
                "entity_field": "store",
                "expected_entities": ["emag"],
            },
            {
                "id": "prices",
                "kind": "sqlite_freshness",
                "path": "prices.db",
                "table": "prices",
                "timestamp_field": "seen_at",
                "max_age_hours": 1.5,
            },
        ],
    }


def write(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "ops-contract.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_example_contract_is_valid() -> None:
    contract = load_contract(EXAMPLE)
    assert contract.project.id == "bf-price-monitor"
    assert {check.kind for check in contract.checks} == {"jsonl_freshness", "sqlite_freshness"}


def test_paths_resolve_relative_to_contract(tmp_path: Path) -> None:
    contract = load_contract(write(tmp_path, base_contract()))
    assert contract.checks[0].resolve_path(tmp_path) == (tmp_path / "runs.jsonl").resolve()


def test_sqlite_check_accepts_generic_positive_filter_name(tmp_path: Path) -> None:
    data = base_contract()
    data["checks"][1]["filter_positive_field"] = "price"
    check = load_contract(write(tmp_path, data)).checks[1]
    assert isinstance(check, SqliteFreshnessCheck)
    assert check.where_positive_column == "price"


def _set(*keys: str | int, value: object) -> Callable[[dict[str, Any]], None]:
    def mutate(data: dict[str, Any]) -> None:
        target: Any = data
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return mutate


def _github(repo: str, *workflows: str) -> Callable[[dict[str, Any]], None]:
    return _set("github_actions", value={"repo": repo, "workflows": list(workflows)})


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (_set("schema_version", value=2), "schema_version"),
        (_set("surprise", value=1), "surprise"),
        (_set("project", "id", value="has:colon"), "project.id"),
        (_set("runtimes", 0, "type", value="lambda"), "runtimes.0.type"),
        (_set("runtimes", 0, "active", value="yes"), "runtimes.0.active"),
        (_set("checks", 0, "kind", value="csv_freshness"), "checks.0"),
        (_set("checks", 0, "max_age_hours", value=0), "max_age_hours"),
        (_set("checks", 0, "max_age_hours", value=float("inf")), "max_age_hours"),
        (_set("checks", 0, "entity_field", value=None), "requires entity_field"),
        (_set("checks", 0, "expected_entities", value=["emag", "emag"]), "duplicate expected"),
        (_set("checks", 0, "expected_entities", value=["@source"]), "expected_entities"),
        (_set("checks", 1, "id", value="runs"), "duplicate check id: runs"),
        (_set("checks", 1, "table", value="prices; DROP TABLE prices"), "table"),
        (_set("checks", 1, "timestamp_field", value='seen_at" --'), "timestamp_field"),
        (_set("github_actions", value={"repo": "o/r", "workflows": []}), "workflows"),
        (_github("o/..", "ci.yml"), "github_actions.repo"),
        (_github("https://github.com/o/r", "ci.yml"), "github_actions.repo"),
        (_github("o/r", "../ci.yml"), "github_actions.workflows.0"),
        (_github("o/r", "ci.yml", "ci.yml"), "duplicate workflow: ci.yml"),
    ],
)
def test_invalid_contracts_name_the_problem(
    tmp_path: Path, mutate: Callable[[dict[str, Any]], None], expected: str
) -> None:
    data = base_contract()
    mutate(data)
    with pytest.raises(ContractError, match=expected):
        load_contract(write(tmp_path, data))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "mapping"),
        ("- a", "mapping"),
        ("a: [", "invalid YAML"),
        ("schema_version: 1\nschema_version: 1", "duplicate key"),
        ("!!python/object/apply:os.getcwd []", "invalid YAML"),
    ],
)
def test_malformed_yaml(tmp_path: Path, text: str, expected: str) -> None:
    path = tmp_path / "ops-contract.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ContractError, match=expected):
        load_contract(path)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ContractError, match="cannot read contract"):
        load_contract(tmp_path / "nope.yaml")
