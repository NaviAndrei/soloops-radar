"""Static HTML report: one self-contained file with no scripts or external assets."""

from dataclasses import dataclass
from datetime import datetime

from jinja2 import Environment, PackageLoader, StrictUndefined

from soloops_radar.clock import format_age, format_duration
from soloops_radar.incidents import CheckRun, ImportedRun, Incident, IncidentStore


@dataclass(frozen=True, slots=True)
class ProjectView:
    id: str
    name: str
    checked_at: datetime | None
    last_workflow_run_at: datetime | None
    last_run_at: datetime | None
    last_useful_data_at: datetime | None
    active_incidents: int
    runs: list[CheckRun]
    workflows: list[ImportedRun]


def render_report(store: IncidentStore, now: datetime) -> str:
    runs = store.latest_check_runs()
    incidents = store.incidents()
    active = [incident for incident in incidents if incident.status == "open"]
    environment = Environment(
        loader=PackageLoader("soloops_radar"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters["utc"] = _display_utc
    environment.filters["age"] = lambda moment: format_age(moment, now)
    environment.filters["duration"] = format_duration
    return environment.get_template("report.html.j2").render(
        now=now,
        projects=_projects(runs, store.workflow_runs(), active),
        active=active,
        past=[incident for incident in incidents if incident.status == "recovered"],
        events=store.events(),
        # Workflow incidents are evaluated by import-actions, not by check runs.
        evaluated_keys={run.incident_key for run in runs}
        | {i.incident_key for i in active if i.kind == "workflow_stale"},
        pending_count=len(store.pending_notifications()),
    )


def _projects(
    runs: list[CheckRun], workflows: list[ImportedRun], active: list[Incident]
) -> list[ProjectView]:
    # A project may have been checked, imported from GitHub, or both.
    names = {item.project_id: item.project_name for item in workflows}
    names.update((run.project_id, run.project_name) for run in runs)
    # A workflow that never ran leaves only an incident behind.
    for incident in active:
        names.setdefault(incident.project_id, incident.project_id)
    views = []
    for project_id, name in sorted(names.items()):
        items = [run for run in runs if run.project_id == project_id]
        imported = [item for item in workflows if item.project_id == project_id]
        views.append(
            ProjectView(
                id=project_id,
                name=name,
                checked_at=items[0].checked_at if items else None,
                last_workflow_run_at=max((i.run.started_at for i in imported), default=None),
                last_run_at=max((r.last_run_at for r in items if r.last_run_at), default=None),
                last_useful_data_at=max(
                    (r.last_useful_data_at for r in items if r.last_useful_data_at), default=None
                ),
                active_incidents=sum(incident.project_id == project_id for incident in active),
                runs=items,
                workflows=imported,
            )
        )
    return views


def _display_utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M UTC")
