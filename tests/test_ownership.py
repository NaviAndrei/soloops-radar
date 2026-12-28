from typing import Any

from soloops_radar.checkers.ownership import check_ownership
from soloops_radar.contract import Runtime


def runtime(runtime_id: str, *, active: bool = True, **owns: Any) -> Runtime:
    return Runtime.model_validate(
        {"id": runtime_id, "type": "docker", "active": active, **owns},
    )


def test_two_active_owners_of_a_channel_conflict() -> None:
    results = check_ownership(
        "demo",
        [runtime("a", owns_channels=["bot"]), runtime("b", owns_channels=["bot"])],
    )
    assert [result.ok for result in results] == [False]
    assert results[0].kind == "dual_owner_conflict"
    assert results[0].incident_key == "demo:@ownership:channel:bot"
    assert results[0].evidence["active_owners"] == ["a (docker)", "b (docker)"]


def test_two_active_owners_of_a_job_conflict() -> None:
    results = check_ownership(
        "demo", [runtime("a", owns_jobs=["x"]), runtime("b", owns_jobs=["x"])]
    )
    assert [(result.entity, result.ok) for result in results] == [("job:x", False)]


def test_inactive_owner_does_not_conflict() -> None:
    results = check_ownership(
        "demo", [runtime("a", owns_jobs=["x"]), runtime("b", active=False, owns_jobs=["x"])]
    )
    assert [result.ok for result in results] == [True]


def test_same_name_as_job_and_channel_is_not_a_conflict() -> None:
    results = check_ownership(
        "demo", [runtime("a", owns_jobs=["x"]), runtime("b", owns_channels=["x"])]
    )
    assert all(result.ok for result in results)


def test_one_runtime_listing_a_job_twice_is_not_a_conflict() -> None:
    assert check_ownership("demo", [runtime("a", owns_jobs=["x", "x"])])[0].ok
