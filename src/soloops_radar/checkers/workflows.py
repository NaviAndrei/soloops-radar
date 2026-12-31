"""Detects workflows without a recent successful run."""

from datetime import datetime

from soloops_radar.checkers.base import CheckResult, Evidence
from soloops_radar.clock import format_age, format_utc
from soloops_radar.github_actions import WorkflowRun

WORKFLOW_CHECK_ID = "@workflow"


def check_workflow(
    *,
    project_id: str,
    repo: str,
    workflow: str,
    latest: WorkflowRun | None,
    last_success: WorkflowRun | None,
    max_age_hours: float,
    now: datetime,
) -> CheckResult:
    ok = (
        last_success is not None
        and (now - last_success.started_at).total_seconds() <= max_age_hours * 3600
    )
    if last_success is None:
        summary = f"{workflow}: no successful run found"
    else:
        summary = f"{workflow}: last successful run {format_age(last_success.started_at, now)}"
    if not ok:
        summary += f" (limit {max_age_hours:g}h)"
        if latest is not None:
            summary += f", latest run {format_age(latest.started_at, now)}: {latest.result}"

    evidence: Evidence = {
        "repo": repo,
        "workflow": workflow,
        "max_success_age_hours": max_age_hours,
        "last_success_at": format_utc(last_success.started_at) if last_success else None,
        "last_success_url": last_success.url if last_success else None,
        "latest_result": latest.result if latest else None,
        "latest_run_url": latest.url if latest else None,
    }
    return CheckResult(
        project_id=project_id,
        check_id=WORKFLOW_CHECK_ID,
        entity=workflow,
        kind="workflow_stale",
        ok=ok,
        summary=summary,
        evidence=evidence,
    )
