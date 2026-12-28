import json
import runpy
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner, Result

from soloops_radar.cli import app
from soloops_radar.incidents import IncidentStore

EXAMPLES = Path(__file__).parents[1] / "examples"
NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
EMAG = "bf-price-monitor:site-runs:emag"
CHANNEL = "bf-price-monitor:@ownership:channel:telegram-deals-bot"


def soloops(*args: object) -> Result:
    return CliRunner().invoke(app, [str(arg) for arg in args])


@pytest.fixture
def contract(tmp_path: Path) -> Path:
    runpy.run_path(str(EXAMPLES / "seed_demo.py"))["seed"](tmp_path / "data", NOW)
    return Path(shutil.copy(EXAMPLES / "bf-price-monitor.ops-contract.yaml", tmp_path))


def append_run(contract: Path, moment: datetime, products: int) -> None:
    with (contract.parent / "data" / "site_runs.jsonl").open("a", encoding="utf-8") as stream:
        for store in ("emag", "flanco", "pcgarage"):
            parsed = products if store == "emag" else 40
            record = {"finished_at": moment.isoformat(), "store": store, "products_parsed": parsed}
            stream.write(json.dumps(record) + "\n")


def test_quarantined_store_from_detection_to_reopening(contract: Path, tmp_path: Path) -> None:
    db, out = tmp_path / "radar.db", tmp_path / "report.html"
    sources = [contract.parent / "data" / name for name in ("site_runs.jsonl", "observations.db")]
    before = [source.read_bytes() for source in sources]

    first = soloops("check", contract, "--db", db, "--now", NOW.isoformat())
    assert first.exit_code == 0, first.output
    assert "last useful record 9d ago" in first.output
    assert "latest run 2h ago had products_parsed=0" in first.output
    assert [source.read_bytes() for source in sources] == before
    with IncidentStore.open_read_only(db) as store:
        assert {incident.incident_key for incident in store.incidents()} == {EMAG, CHANNEL}
        assert len(store.pending_notifications()) == 2

    repeat = soloops("check", contract, "--db", db, "--now", (NOW + timedelta(hours=1)).isoformat())
    assert "Pending notifications: 2." in repeat.output

    recovered_at = NOW + timedelta(hours=12)
    append_run(contract, recovered_at, products=35)
    soloops("check", contract, "--db", db, "--now", recovered_at.isoformat())

    broken_at = recovered_at + timedelta(hours=30)
    append_run(contract, broken_at, products=0)
    last = soloops("check", contract, "--db", db, "--now", broken_at.isoformat())
    assert "reopened" in last.output

    with IncidentStore.open_read_only(db) as store:
        emag = [event.event_type for event in store.events() if event.incident_key == EMAG]
    assert emag == ["reopened", "recovered", "opened"]

    rendered = soloops("report", "--db", db, "--out", out, "--now", broken_at.isoformat())
    assert rendered.exit_code == 0, rendered.output
    html = out.read_text(encoding="utf-8")
    assert "emag: last useful record 30h ago" in html
    assert "gha-self-hosted (github_actions)" in html
    assert "episode 2" in html
    for external in ("<script", "http://", "https://", "<link"):
        assert external not in html


def test_report_escapes_monitored_data(tmp_path: Path) -> None:
    record = {"ts": "2026-01-01T00:00:00Z", "store": "<script>alert(1)</script>"}
    (tmp_path / "runs.jsonl").write_text(json.dumps(record), encoding="utf-8")
    contract = tmp_path / "ops-contract.yaml"
    contract.write_text(
        "schema_version: 1\n"
        "project: {id: demo, name: Demo}\n"
        "checks:\n"
        "  - {id: runs, kind: jsonl_freshness, path: runs.jsonl, timestamp_field: ts,"
        " max_age_hours: 1, entity_field: store}\n",
        encoding="utf-8",
    )
    db, out = tmp_path / "radar.db", tmp_path / "report.html"
    assert soloops("check", contract, "--db", db, "--now", NOW.isoformat()).exit_code == 0
    assert soloops("report", "--db", db, "--out", out).exit_code == 0
    html = out.read_text(encoding="utf-8")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_validate(contract: Path, tmp_path: Path) -> None:
    assert soloops("validate", contract).exit_code == 0
    broken = tmp_path / "broken.yaml"
    broken.write_text("schema_version: 1\nproject: {id: demo}\n", encoding="utf-8")
    result = soloops("validate", broken)
    assert result.exit_code == 1
    assert "project.name: Field required" in result.output


def test_state_database_cannot_be_a_monitored_source(contract: Path) -> None:
    monitored = contract.parent / "data" / "observations.db"
    before = monitored.read_bytes()
    result = soloops("check", contract, "--db", monitored)
    assert result.exit_code == 1
    assert "monitored source" in result.output
    assert monitored.read_bytes() == before


def test_usage_errors(contract: Path, tmp_path: Path) -> None:
    db = tmp_path / "radar.db"
    assert soloops("check", contract, "--db", db, "--now", "yesterday").exit_code == 1
    assert soloops("report", "--db", db, "--out", tmp_path / "r.html").exit_code == 1
    assert not db.exists()
