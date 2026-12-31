"""Read-only import of the latest GitHub Actions run of each declared workflow."""

import http.client
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta

from pydantic import AwareDatetime, BaseModel, ValidationError

API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"
TIMEOUT_SECONDS = 15


class ImportFailure(Exception):
    """A workflow could not be read. The message is ready to show and never holds the token."""


@dataclass(frozen=True, slots=True)
class WorkflowRun:
    repo: str
    workflow: str
    run_id: int
    run_attempt: int
    event: str
    branch: str | None
    status: str
    conclusion: str | None
    started_at: datetime
    finished_at: datetime | None

    @property
    def result(self) -> str:
        return self.conclusion or self.status

    @property
    def duration(self) -> timedelta | None:
        """Approximate: GitHub reports the last update of a run, not its exact end."""
        return self.finished_at - self.started_at if self.finished_at else None

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/actions/runs/{self.run_id}"


class _RunPayload(BaseModel):
    id: int
    run_attempt: int = 1
    event: str
    head_branch: str | None
    status: str
    conclusion: str | None
    run_started_at: AwareDatetime
    updated_at: AwareDatetime


class _RunsPayload(BaseModel):
    workflow_runs: list[_RunPayload]


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would forward the Authorization header to the redirect target."""

    def redirect_request(self, *_: object) -> None:
        return None


def clean_token(value: str | None) -> str | None:
    """Reject values that http.client would echo back in its own error message."""
    token = (value or "").strip()
    if not token:
        return None
    if not token.isascii() or not token.isprintable() or " " in token:
        raise ImportFailure("GITHUB_TOKEN contains characters that are not valid in a token")
    return token


def fetch_latest_run(
    repo: str, workflow: str, token: str | None, *, successful: bool = False
) -> WorkflowRun | None:
    """Return the newest (successful) run of ``workflow``, or None when there is none."""
    query = "per_page=1&status=success" if successful else "per_page=1"
    body = _get(f"/repos/{repo}/actions/workflows/{workflow}/runs?{query}", token)
    try:
        runs = _RunsPayload.model_validate(json.loads(body)).workflow_runs
    except (ValueError, ValidationError) as exc:
        raise ImportFailure("GitHub returned an unexpected response") from exc
    if not runs:
        return None
    run = runs[0]
    return WorkflowRun(
        repo=repo,
        workflow=workflow,
        run_id=run.id,
        run_attempt=run.run_attempt,
        event=run.event,
        branch=run.head_branch,
        status=run.status,
        conclusion=run.conclusion,
        started_at=run.run_started_at,
        finished_at=run.updated_at if run.status == "completed" else None,
    )


def _get(path: str, token: str | None) -> bytes:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "soloops-radar",
        "X-GitHub-Api-Version": API_VERSION,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(API_URL + path, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirects)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            body: bytes = response.read()
            return body
    except urllib.error.HTTPError as exc:
        with exc:
            raise ImportFailure(_explain(exc, token)) from exc
    except urllib.error.URLError as exc:
        raise ImportFailure(f"cannot reach GitHub: {exc.reason}") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise ImportFailure(f"cannot read from GitHub: {exc or type(exc).__name__}") from exc


def _explain(error: urllib.error.HTTPError, token: str | None) -> str:
    limited = error.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in error.headers
    if error.code == 429 or (error.code == 403 and limited):
        hint = "" if token else "; set GITHUB_TOKEN for a higher limit"
        return f"GitHub rate limit reached{hint}"
    if error.code == 401:
        return "GitHub rejected GITHUB_TOKEN"
    if error.code == 403:
        return "access denied; the token needs read access to Actions"
    if error.code == 404:
        hint = "" if token else "; private repositories need GITHUB_TOKEN"
        return f"repository or workflow not found{hint}"
    if 300 <= error.code < 400:
        return "repository has moved; update github_actions.repo in the contract"
    return f"GitHub returned HTTP {error.code}"
