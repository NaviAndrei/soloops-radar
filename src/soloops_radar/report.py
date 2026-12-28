"""Static HTML report: one self-contained file with no scripts or external assets."""

from dataclasses import dataclass
from datetime import datetime

from jinja2 import Environment, PackageLoader, StrictUndefined

from soloops_radar.clock import format_age
from soloops_radar.incidents import CheckRun, Incident, IncidentStore


@dataclass(frozen=True, slots=True)
class ProjectView:
    id: str
    name: str
    checked_at: datetime
    last_run_at: datetime | None
    last_useful_data_at: datetime | None
    active_incidents: int
    runs: list[CheckRun]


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
    return environment.get_template("report.html.j2").render(
        now=now,
        projects=_projects(runs, active),
        active=active,
        past=[incident for incident in incidents if incident.status == "recovered"],
        events=store.events(),
        evaluated_keys={run.incident_key for run in runs},
        pending_count=len(store.pending_notifications()),
    )


def _projects(runs: list[CheckRun], active: list[Incident]) -> list[ProjectView]:
    grouped: dict[str, list[CheckRun]] = {}
    for run in runs:
        grouped.setdefault(run.project_id, []).append(run)
    return [
        ProjectView(
            id=project_id,
            name=items[0].project_name,
            checked_at=items[0].checked_at,
            last_run_at=max((r.last_run_at for r in items if r.last_run_at), default=None),
            last_useful_data_at=max(
                (r.last_useful_data_at for r in items if r.last_useful_data_at), default=None
            ),
            active_incidents=sum(incident.project_id == project_id for incident in active),
            runs=items,
        )
        for project_id, items in grouped.items()
    ]


def _display_utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M UTC")
