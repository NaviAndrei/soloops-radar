"""The importer runs against a local HTTP server, so tests never contact GitHub."""

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner, Result

from soloops_radar import github_actions
from soloops_radar.cli import app
from soloops_radar.github_actions import ImportFailure, clean_token, fetch_latest_run
from soloops_radar.incidents import MIGRATIONS, IncidentStore

FIXTURE = Path(__file__).parent / "fixtures" / "github_workflow_runs.json"
TOKEN = "test-token-value"
REPO = "octo/shop"


@dataclass
class FakeGitHub:
    """Responses by workflow file: (status, body, headers)."""

    url: str = ""
    responses: dict[str, tuple[int, bytes, dict[str, str]]] = field(default_factory=dict)
    requests: list[tuple[str, str, dict[str, str]]] = field(default_factory=list)

    def reply(
        self, workflow: str, body: object, status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.responses[workflow] = (status, raw, headers or {})


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    fake = FakeGitHub()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            headers = {name.lower(): value for name, value in self.headers.items()}
            fake.requests.append((self.command, self.path, headers))
            workflow = self.path.split("/workflows/")[-1].split("/")[0]
            key = f"{workflow}?success" if "status=success" in self.path else workflow
            status, body, extra = fake.responses.get(key, (404, b"{}", {}))
            self.send_response(status)
            for name, value in extra.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        fake.url = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(github_actions, "API_URL", fake.url)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        yield fake
        server.shutdown()
        thread.join()


def payload(**changes: object) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data["workflow_runs"][0].update(changes)
    return data


def write_contract(
    directory: Path, workflows: list[str], repo: str = REPO, max_age: float | None = None
) -> Path:
    path = directory / "ops-contract.yaml"
    source: dict[str, object] = {"repo": repo, "workflows": workflows}
    if max_age is not None:
        source["max_success_age_hours"] = max_age
    data = {
        "schema_version": 1,
        "project": {"id": "shop", "name": "Shop"},
        "github_actions": source,
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def soloops(*args: object) -> Result:
    return CliRunner().invoke(app, [str(arg) for arg in args])


def test_completed_run(github: FakeGitHub) -> None:
    github.reply("monitor.yml", payload())
    run = fetch_latest_run(REPO, "monitor.yml", None)
    assert run is not None
    assert (run.run_id, run.event, run.branch) == (52382393746, "schedule", "main")
    assert (run.status, run.result) == ("completed", "success")
    assert run.started_at == datetime(2026, 12, 28, 20, 47, 23, tzinfo=UTC)
    assert run.duration == timedelta(seconds=36)
    assert run.url == "https://github.com/octo/shop/actions/runs/52382393746"

    method, path, headers = github.requests[0]
    assert method == "GET"
    assert path == "/repos/octo/shop/actions/workflows/monitor.yml/runs?per_page=1"
    assert "authorization" not in headers


def test_running_workflow_has_no_duration(github: FakeGitHub) -> None:
    github.reply("monitor.yml", payload(status="in_progress", conclusion=None))
    run = fetch_latest_run(REPO, "monitor.yml", None)
    assert run is not None
    assert run.result == "in_progress"
    assert run.duration is None


def test_workflow_without_runs(github: FakeGitHub) -> None:
    github.reply("monitor.yml", {"total_count": 0, "workflow_runs": []})
    assert fetch_latest_run(REPO, "monitor.yml", None) is None


def test_token_is_sent_but_not_to_redirect_targets(github: FakeGitHub) -> None:
    github.reply("monitor.yml", {}, 301, {"Location": f"{github.url}/elsewhere"})
    with pytest.raises(ImportFailure, match="has moved"):
        fetch_latest_run(REPO, "monitor.yml", TOKEN)
    assert len(github.requests) == 1
    assert github.requests[0][2]["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    ("status", "headers", "token", "expected"),
    [
        (401, {}, TOKEN, "rejected GITHUB_TOKEN"),
        (403, {}, TOKEN, "needs read access"),
        (403, {"x-ratelimit-remaining": "0"}, None, "rate limit reached; set GITHUB_TOKEN"),
        (403, {"retry-after": "60"}, TOKEN, "rate limit reached$"),
        (429, {}, TOKEN, "rate limit reached$"),
        (404, {}, None, "private repositories need GITHUB_TOKEN"),
        (500, {}, None, "HTTP 500"),
    ],
)
def test_http_errors_are_explained(
    github: FakeGitHub, status: int, headers: dict[str, str], token: str | None, expected: str
) -> None:
    github.reply("monitor.yml", {}, status, headers)
    with pytest.raises(ImportFailure, match=expected) as caught:
        fetch_latest_run(REPO, "monitor.yml", token)
    assert TOKEN not in str(caught.value)


@pytest.mark.parametrize("body", [b"<html>", b"\xff", b"[]", b'{"workflow_runs": [{"id": 1}]}'])
def test_unexpected_body(github: FakeGitHub, body: bytes) -> None:
    github.reply("monitor.yml", body)
    with pytest.raises(ImportFailure, match="unexpected response"):
        fetch_latest_run(REPO, "monitor.yml", None)


def test_unreachable_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(github_actions, "API_URL", "http://127.0.0.1:1")
    monkeypatch.setattr(github_actions, "TIMEOUT_SECONDS", 2)
    with pytest.raises(ImportFailure, match="cannot re"):
        fetch_latest_run(REPO, "monitor.yml", None)


def test_malformed_token_is_not_echoed() -> None:
    assert clean_token(None) is None
    assert clean_token("  ") is None
    assert clean_token(f"{TOKEN}\n") == TOKEN
    with pytest.raises(ImportFailure) as caught:
        clean_token("secret\nvalue")
    assert "secret" not in str(caught.value)


def test_import_then_report(
    github: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, out = tmp_path / "radar.db", tmp_path / "report.html"
    contract = write_contract(tmp_path, ["monitor.yml", "build.yml"])
    github.reply("monitor.yml", payload())
    github.reply("build.yml", payload(id=7, conclusion="failure", head_branch="<script>"))
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)

    imported = soloops("import-actions", contract, "--db", db)
    assert imported.exit_code == 0, imported.output
    assert "36s" in imported.output
    assert soloops("report", "--db", db, "--out", out).exit_code == 0
    html = out.read_text(encoding="utf-8")
    assert 'href="https://github.com/octo/shop/actions/runs/52382393746"' in html
    assert '<td class="bad">failure</td>' in html
    assert "<script" not in html
    assert "Healthy" not in html

    stored = b"".join(path.read_bytes() for path in tmp_path.glob("radar.db*"))
    assert TOKEN.encode() not in stored
    assert TOKEN not in html + imported.output
    with IncidentStore.open_read_only(db) as store:
        assert store.incidents() == []


def test_failed_import_keeps_previous_run(github: FakeGitHub, tmp_path: Path) -> None:
    db = tmp_path / "radar.db"
    contract = write_contract(tmp_path, ["monitor.yml", "build.yml"])
    github.reply("monitor.yml", payload(id=1))
    github.reply("build.yml", payload(id=2))
    assert soloops("import-actions", contract, "--db", db).exit_code == 0

    github.reply("monitor.yml", {}, 500)
    github.reply("build.yml", payload(id=3))
    result = soloops("import-actions", contract, "--db", db)
    assert result.exit_code == 1
    assert "monitor.yml: GitHub returned HTTP 500" in result.output
    with IncidentStore.open_read_only(db) as store:
        stored = {item.run.workflow: item for item in store.workflow_runs()}
    assert {name: item.run.run_id for name, item in stored.items()} == {
        "monitor.yml": 1,
        "build.yml": 3,
    }
    assert stored["monitor.yml"].imported_at < stored["build.yml"].imported_at


def test_undeclared_workflows_are_removed(github: FakeGitHub, tmp_path: Path) -> None:
    db = tmp_path / "radar.db"
    github.reply("monitor.yml", payload(id=1))
    github.reply("build.yml", payload(id=2))
    soloops("import-actions", write_contract(tmp_path, ["monitor.yml", "build.yml"]), "--db", db)
    soloops("import-actions", write_contract(tmp_path, ["build.yml"]), "--db", db)
    with IncidentStore.open_read_only(db) as store:
        assert [item.run.workflow for item in store.workflow_runs()] == ["build.yml"]

    # After a repository change, runs of the old repository must not stay behind.
    github.reply("build.yml", {}, 500)
    soloops("import-actions", write_contract(tmp_path, ["build.yml"], "octo/new"), "--db", db)
    with IncidentStore.open_read_only(db) as store:
        assert store.workflow_runs() == []


def test_import_needs_a_github_actions_section(tmp_path: Path) -> None:
    contract = tmp_path / "ops-contract.yaml"
    contract.write_text(
        "schema_version: 1\nproject: {id: a, name: A}\n"
        "runtimes: [{id: pc, type: local, active: true}]\n",
        encoding="utf-8",
    )
    db = tmp_path / "radar.db"
    result = soloops("import-actions", contract, "--db", db)
    assert result.exit_code == 1
    assert "no github_actions section" in result.output
    assert not db.exists()


def test_version_1_database_is_upgraded(
    github: FakeGitHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "radar.db"
    with monkeypatch.context() as patch:
        patch.setattr("soloops_radar.incidents.MIGRATIONS", MIGRATIONS[:1])
        IncidentStore.open(db).__exit__()
    outdated = soloops("report", "--db", db, "--out", tmp_path / "report.html")
    assert outdated.exit_code == 1
    assert "run 'soloops check' to upgrade it" in outdated.output

    github.reply("monitor.yml", payload())
    contract = write_contract(tmp_path, ["monitor.yml"])
    assert soloops("import-actions", contract, "--db", db).exit_code == 0
    with IncidentStore.open_read_only(db) as store:
        assert len(store.workflow_runs()) == 1
