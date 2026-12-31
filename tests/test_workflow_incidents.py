"""Incidents for workflows without a recent successful run."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_github_actions import FakeGitHub, github, payload, soloops, write_contract

from soloops_radar.incidents import IncidentStore

__all__ = ["github"]

KEY = "shop:@workflow:backup.yml"
NO_RUNS = {"total_count": 0, "workflow_runs": []}


def run_at(hours_ago: float, conclusion: str = "success", run_id: int = 1) -> dict[str, Any]:
    started = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    return payload(id=run_id, conclusion=conclusion, run_started_at=started, updated_at=started)


def import_backup(directory: Path, max_age: float | None = 30) -> str:
    contract = write_contract(directory, ["backup.yml"], max_age=max_age)
    result = soloops("import-actions", contract, "--db", directory / "radar.db")
    assert result.exit_code == 0, result.output
    return result.output


def state(directory: Path) -> tuple[list[tuple[str, int, str]], list[tuple[str, str]]]:
    with IncidentStore.open_read_only(directory / "radar.db") as store:
        incidents = [(i.incident_key, i.episode_number, i.status) for i in store.incidents()]
        return sorted(incidents), store.pending_notifications()


def test_recent_success_opens_nothing(github: FakeGitHub, tmp_path: Path) -> None:
    github.reply("backup.yml", run_at(2))
    assert "ok  -  backup.yml" in import_backup(tmp_path)
    assert state(tmp_path) == ([], [])
    assert len(github.requests) == 1


def test_recent_success_covers_a_later_failure(github: FakeGitHub, tmp_path: Path) -> None:
    github.reply("backup.yml", run_at(1, "failure", 2))
    github.reply("backup.yml?success", run_at(20))
    import_backup(tmp_path)
    assert state(tmp_path) == ([], [])
    assert github.requests[1][1].endswith("/runs?per_page=1&status=success")


def test_outage_recovery_and_new_episode(github: FakeGitHub, tmp_path: Path) -> None:
    github.reply("backup.yml", run_at(1, "failure", 2))
    github.reply("backup.yml?success", run_at(50))
    assert "FAIL  opened" in import_backup(tmp_path)
    assert "FAIL  ongoing" in import_backup(tmp_path)
    assert state(tmp_path) == ([(KEY, 1, "open")], [(f"{KEY}#1", "incident_opened")])

    github.reply("backup.yml", run_at(0.5, run_id=3))
    assert "ok  recovered" in import_backup(tmp_path)

    github.reply("backup.yml", run_at(40, run_id=3))
    assert "FAIL  reopened" in import_backup(tmp_path)
    incidents, pending = state(tmp_path)
    assert incidents == [(KEY, 1, "recovered"), (KEY, 2, "open")]
    assert [kind for _, kind in pending] == [
        "incident_opened",
        "incident_recovered",
        "incident_opened",
    ]


@pytest.mark.parametrize("latest", [NO_RUNS, run_at(1, "failure")])
def test_never_successful(github: FakeGitHub, tmp_path: Path, latest: dict[str, Any]) -> None:
    github.reply("backup.yml", latest)
    github.reply("backup.yml?success", NO_RUNS)
    assert "no successful run found" in import_backup(tmp_path)
    out = tmp_path / "report.html"
    assert soloops("report", "--db", tmp_path / "radar.db", "--out", out).exit_code == 0
    html = out.read_text(encoding="utf-8")
    assert "workflow_stale" in html
    assert "Not evaluated in the latest run" not in html


@pytest.mark.parametrize("failing", ["backup.yml", "backup.yml?success"])
def test_unreadable_github_keeps_state(github: FakeGitHub, tmp_path: Path, failing: str) -> None:
    github.reply("backup.yml", run_at(1, "failure"))
    github.reply("backup.yml?success", run_at(50))
    import_backup(tmp_path)
    before = state(tmp_path)

    github.reply(failing, {}, 500)
    contract = write_contract(tmp_path, ["backup.yml"], max_age=30)
    result = soloops("import-actions", contract, "--db", tmp_path / "radar.db")
    assert result.exit_code == 1
    assert "Active incidents: 1." in result.output
    assert state(tmp_path) == before


@pytest.mark.parametrize("command", ["import-actions", "check"])
def test_removing_the_limit_closes_the_incident(
    github: FakeGitHub, tmp_path: Path, command: str
) -> None:
    github.reply("backup.yml", run_at(50))
    import_backup(tmp_path)
    contract = write_contract(tmp_path, ["backup.yml"])
    assert soloops(command, contract, "--db", tmp_path / "radar.db").exit_code == 0
    assert state(tmp_path)[0] == [(KEY, 1, "recovered")]


def test_check_leaves_workflow_incidents_open(github: FakeGitHub, tmp_path: Path) -> None:
    github.reply("backup.yml", run_at(50))
    import_backup(tmp_path)
    contract = write_contract(tmp_path, ["backup.yml"], max_age=30)
    result = soloops("check", contract, "--db", tmp_path / "radar.db")
    assert result.exit_code == 0, result.output
    assert "Active incidents: 1." in result.output
    assert "Warning" not in result.output
    assert state(tmp_path)[0] == [(KEY, 1, "open")]


def test_report_shows_last_success(github: FakeGitHub, tmp_path: Path) -> None:
    github.reply("backup.yml", run_at(1, "failure"))
    github.reply("backup.yml?success", run_at(50))
    import_backup(tmp_path)
    out = tmp_path / "report.html"
    assert soloops("report", "--db", tmp_path / "radar.db", "--out", out).exit_code == 0
    assert "<th>Last success</th>" in out.read_text(encoding="utf-8")


@pytest.mark.parametrize("value", [0, -1, float("inf"), "soon"])
def test_invalid_limit(tmp_path: Path, value: object) -> None:
    contract = write_contract(tmp_path, ["backup.yml"])
    data = yaml.safe_load(contract.read_text(encoding="utf-8"))
    data["github_actions"]["max_success_age_hours"] = value
    contract.write_text(yaml.safe_dump(data), encoding="utf-8")
    result = soloops("validate", contract)
    assert result.exit_code == 1
    assert "max_success_age_hours" in result.output
