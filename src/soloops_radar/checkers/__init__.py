"""Read-only checkers. Each one turns contract declarations into CheckResult values."""

from datetime import datetime
from pathlib import Path

from soloops_radar.checkers.base import CheckResult
from soloops_radar.checkers.jsonl import check_jsonl
from soloops_radar.checkers.ownership import check_ownership
from soloops_radar.checkers.sqlite_ro import check_sqlite
from soloops_radar.contract import Contract, JsonlFreshnessCheck

__all__ = ["CheckResult", "run_checks"]


def run_checks(contract: Contract, base_dir: Path, now: datetime) -> list[CheckResult]:
    project_id = contract.project.id
    results: list[CheckResult] = []
    for check in contract.checks:
        if isinstance(check, JsonlFreshnessCheck):
            results.extend(check_jsonl(project_id, check, base_dir, now))
        else:
            results.extend(check_sqlite(project_id, check, base_dir, now))
    results.extend(check_ownership(project_id, contract.runtimes))
    return results
