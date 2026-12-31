"""Command line interface: validate, check, import-actions, report."""

import io
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn

import typer

from soloops_radar.checkers import CheckResult, run_checks
from soloops_radar.checkers.workflows import check_workflow
from soloops_radar.clock import (
    Clock,
    fixed_clock,
    format_duration,
    format_utc,
    parse_utc,
    system_clock,
)
from soloops_radar.contract import Contract, ContractError, load_contract
from soloops_radar.github_actions import (
    ImportFailure,
    WorkflowRun,
    clean_token,
    fetch_latest_run,
)
from soloops_radar.incidents import IncidentStore, RunOutcome, StateError
from soloops_radar.report import render_report

app = typer.Typer(
    help="Checks that automations still produce useful output.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)

ContractPath = Annotated[Path, typer.Argument(help="Path to ops-contract.yaml.")]
DbPath = Annotated[Path, typer.Option("--db", help="SoloOps Radar state database.")]
NowText = Annotated[
    str | None, typer.Option("--now", help="Evaluate at this ISO-8601 time; UTC if no offset.")
]


@app.callback()
def main() -> None:
    # Legacy Windows code pages cannot print every entity name.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")


@app.command()
def validate(contract_path: ContractPath) -> None:
    """Validate a contract file."""
    contract = _load(contract_path)
    typer.echo(
        f"OK: {contract.project.id} ({len(contract.checks)} checks,"
        f" {len(contract.runtimes)} runtimes)"
    )


@app.command()
def check(contract_path: ContractPath, db: DbPath, now: NowText = None) -> None:
    """Run all checks and update incidents. Exits 0 even when incidents are active."""
    contract = _load(contract_path)
    base_dir = contract_path.resolve().parent
    _protect_sources(contract, contract_path, db)
    moment = _clock(now)()
    results = run_checks(contract, base_dir, moment)
    try:
        with IncidentStore.open(db) as store:
            source = contract.github_actions
            monitored = (
                source.workflows if source and source.max_success_age_hours is not None else []
            )
            outcome = store.record_run(
                contract.project, results, moment, monitored_workflows=monitored
            )
            active = _active_count(store, contract)
            pending = len(store.pending_notifications())
    except StateError as exc:
        _fail(str(exc))
    _print_run(contract, results, outcome, active, pending, moment)


@app.command("import-actions")
def import_actions(contract_path: ContractPath, db: DbPath) -> None:
    """Import the latest run of each declared GitHub Actions workflow.

    With max_success_age_hours, a workflow without a recent successful run opens an
    incident. Only sends GET requests. Reads an optional token from GITHUB_TOKEN. Exits 1
    when any workflow could not be read; its previous run and incident are kept.
    """
    contract = _load(contract_path)
    source = contract.github_actions
    if source is None:
        _fail(f"{contract_path}: no github_actions section in the contract")
    _protect_sources(contract, contract_path, db)
    try:
        token = clean_token(os.environ.get("GITHUB_TOKEN"))
    except ImportFailure as exc:
        _fail(str(exc))

    limit = source.max_success_age_hours
    now = system_clock()
    runs: list[WorkflowRun] = []
    results: list[CheckResult] = []
    successes: dict[str, datetime] = {}
    never_run: list[str] = []
    failures: list[str] = []
    for workflow in source.workflows:
        try:
            run = fetch_latest_run(source.repo, workflow, token)
            success = run if run and run.conclusion == "success" else None
            if limit is not None and run is not None and success is None:
                success = fetch_latest_run(source.repo, workflow, token, successful=True)
        except ImportFailure as exc:
            failures.append(f"{workflow}: {exc}")
            continue
        if success is not None:
            successes[workflow] = success.started_at
        if limit is not None:
            results.append(
                check_workflow(
                    project_id=contract.project.id,
                    repo=source.repo,
                    workflow=workflow,
                    latest=run,
                    last_success=success,
                    max_age_hours=limit,
                    now=now,
                )
            )
        if run is None:
            never_run.append(workflow)
            typer.echo(f"{workflow}: no runs found")
            continue
        runs.append(run)
        duration = f" in {format_duration(run.duration)}" if run.duration is not None else ""
        typer.echo(
            f"{workflow}: {run.result}{duration}, started {format_utc(run.started_at)}, {run.url}"
        )
    try:
        with IncidentStore.open(db) as store:
            outcome = store.record_workflow_runs(
                contract.project,
                source,
                runs,
                now,
                results=results,
                successes=successes,
                never_run=never_run,
            )
            active = _active_count(store, contract)
            pending = len(store.pending_notifications())
    except StateError as exc:
        _fail(str(exc))
    transitions = _transitions(outcome)
    for result in results:
        status = "ok" if result.ok else "FAIL"
        label = transitions.get(result.incident_key, "-")
        typer.echo(f"{status}  {label}  {result.summary}")
    typer.echo(f"Active incidents: {active}. Pending notifications: {pending}.")
    if failures:
        _fail("some workflows were not imported\n  " + "\n  ".join(failures))


@app.command()
def report(
    db: DbPath,
    out: Annotated[Path, typer.Option("--out", help="HTML file to write.")],
    now: NowText = None,
) -> None:
    """Render a static HTML report from the state database."""
    if out.resolve() == db.resolve():
        _fail("--out must not be the state database")
    moment = _clock(now)()
    try:
        with IncidentStore.open_read_only(db) as store:
            html = render_report(store, moment)
    except StateError as exc:
        _fail(str(exc))
    try:
        out.write_text(html, encoding="utf-8")
    except OSError as exc:
        _fail(f"cannot write report: {exc}")
    typer.echo(f"Report written to {out}")


def _load(path: Path) -> Contract:
    try:
        return load_contract(path)
    except ContractError as exc:
        _fail(str(exc))


def _protect_sources(contract: Contract, contract_path: Path, db: Path) -> None:
    base_dir = contract_path.resolve().parent
    protected = {item.resolve_path(base_dir) for item in contract.checks}
    if db.resolve() in protected | {contract_path.resolve()}:
        _fail(f"--db must not point to a monitored source or the contract: {db}")


def _clock(now: str | None) -> Clock:
    if now is None:
        return system_clock
    try:
        return fixed_clock(parse_utc(now))
    except ValueError as exc:
        _fail(f"invalid --now value: {exc}")


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _active_count(store: IncidentStore, contract: Contract) -> int:
    return sum(
        incident.status == "open" and incident.project_id == contract.project.id
        for incident in store.incidents()
    )


def _transitions(outcome: RunOutcome) -> dict[str, str]:
    return {
        key: label
        for label, keys in (
            ("opened", outcome.opened),
            ("reopened", outcome.reopened),
            ("ongoing", outcome.ongoing),
            ("recovered", outcome.recovered),
        )
        for key in keys
    }


def _print_run(
    contract: Contract,
    results: list[CheckResult],
    outcome: RunOutcome,
    active: int,
    pending: int,
    moment: datetime,
) -> None:
    transitions = _transitions(outcome)
    rows = [("STATUS", "INCIDENT", "CHECK", "ENTITY", "DETAIL")]
    rows += [
        (
            "ok" if result.ok else "FAIL",
            transitions.get(result.incident_key, "-"),
            result.check_id,
            result.entity,
            result.summary,
        )
        for result in results
    ]
    widths = [max(len(row[column]) for row in rows) for column in range(4)]
    typer.echo(f"{contract.project.name} at {format_utc(moment)}")
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row[:4], widths, strict=True)]
        typer.echo("  ".join([*cells, row[4]]))
    for key in outcome.unevaluated:
        typer.echo(f"Warning: {key} is still open but was not evaluated in this run")
    typer.echo(f"Active incidents: {active}. Pending notifications: {pending}.")


if __name__ == "__main__":
    app()
