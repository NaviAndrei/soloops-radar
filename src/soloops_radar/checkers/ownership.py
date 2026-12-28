"""Detects jobs and notification channels claimed by more than one active runtime."""

from collections import defaultdict
from collections.abc import Iterable

from soloops_radar.checkers.base import CheckResult
from soloops_radar.contract import Runtime

OWNERSHIP_CHECK_ID = "@ownership"


def check_ownership(project_id: str, runtimes: Iterable[Runtime]) -> list[CheckResult]:
    """Return one result per declared resource, so resolved conflicts can recover."""
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    for runtime in runtimes:
        for resource, names in (("job", runtime.owns_jobs), ("channel", runtime.owns_channels)):
            for name in names:
                active_owners = owners[resource, name]
                if runtime.active:
                    active_owners.add(f"{runtime.id} ({runtime.type})")

    results: list[CheckResult] = []
    for (resource, name), active in sorted(owners.items()):
        conflict = len(active) > 1
        listed = sorted(active)
        summary = (
            f"{resource} {name} has {len(active)} active owners: {', '.join(listed)}"
            if conflict
            else f"{resource} {name}: {listed[0] if listed else 'no active owner'}"
        )
        results.append(
            CheckResult(
                project_id=project_id,
                check_id=OWNERSHIP_CHECK_ID,
                entity=f"{resource}:{name}",
                kind="dual_owner_conflict",
                ok=not conflict,
                summary=summary,
                evidence={"resource": resource, "name": name, "active_owners": listed},
            )
        )
    return results
