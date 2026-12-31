"""Pydantic models and YAML loader for ``ops-contract.yaml`` (schema version 1)."""

from collections import Counter
from collections.abc import Hashable, Iterable
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

# Ids become parts of incident keys, which use ":" as separator and "@" for built-in checks.
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
SqlIdentifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
NonEmptyStr = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
# These two become parts of a GitHub API path.
RepoName = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9_-]+/[A-Za-z0-9._-]*[A-Za-z0-9_-][A-Za-z0-9._-]*$"),
]
WorkflowFile = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]+\.ya?ml$")]
EntityName = Annotated[str, StringConstraints(pattern=r"^[^@\s]([^\r\n]*\S)?$")]


class ContractError(Exception):
    """The contract file is unreadable or invalid. The message is ready to show to users."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Project(StrictModel):
    id: Identifier
    name: NonEmptyStr
    repo: NonEmptyStr | None = None


class Runtime(StrictModel):
    id: Identifier
    type: Literal["github_actions", "docker", "cron", "local"]
    active: bool
    owns_jobs: list[NonEmptyStr] = Field(default_factory=list)
    owns_channels: list[NonEmptyStr] = Field(default_factory=list)


class GitHubActions(StrictModel):
    repo: RepoName
    workflows: list[WorkflowFile] = Field(min_length=1)
    # Without it, runs are only imported and shown.
    max_success_age_hours: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _check_workflows(self) -> Self:
        _reject_duplicates("workflow", self.workflows)
        return self


class FreshnessCheck(StrictModel):
    id: Identifier
    path: NonEmptyStr
    max_age_hours: float = Field(gt=0, allow_inf_nan=False)
    expected_entities: list[EntityName] | None = Field(default=None, min_length=1)

    def resolve_path(self, base_dir: Path) -> Path:
        """Relative paths are relative to the contract file, not the working directory."""
        return (base_dir / self.path).resolve()


class JsonlFreshnessCheck(FreshnessCheck):
    kind: Literal["jsonl_freshness"]
    timestamp_field: NonEmptyStr
    entity_field: NonEmptyStr | None = None
    filter_positive_field: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _check_entities(self) -> Self:
        _validate_entities(self.entity_field, self.expected_entities)
        return self


class SqliteFreshnessCheck(FreshnessCheck):
    kind: Literal["sqlite_freshness"]
    table: SqlIdentifier
    timestamp_field: SqlIdentifier
    entity_field: SqlIdentifier | None = None
    # Both spellings mean the same thing; supplying both is rejected as an extra key.
    where_positive_column: SqlIdentifier | None = Field(
        default=None,
        validation_alias=AliasChoices("where_positive_column", "filter_positive_field"),
    )

    @model_validator(mode="after")
    def _check_entities(self) -> Self:
        _validate_entities(self.entity_field, self.expected_entities)
        return self


type Check = Annotated[JsonlFreshnessCheck | SqliteFreshnessCheck, Field(discriminator="kind")]


class Contract(StrictModel):
    schema_version: Literal[1]
    project: Project
    runtimes: list[Runtime] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    github_actions: GitHubActions | None = None

    @model_validator(mode="after")
    def _check_unique_ids(self) -> Self:
        _reject_duplicates("runtime id", (runtime.id for runtime in self.runtimes))
        _reject_duplicates("check id", (check.id for check in self.checks))
        if not self.runtimes and not self.checks and self.github_actions is None:
            raise ValueError("declare at least one runtime, check or workflow")
        return self


def _reject_duplicates(label: str, values: Iterable[str]) -> None:
    duplicates = sorted(value for value, count in Counter(values).items() if count > 1)
    if duplicates:
        raise ValueError(f"duplicate {label}: {', '.join(duplicates)}")


def _validate_entities(entity_field: str | None, expected: list[str] | None) -> None:
    if expected is None:
        return
    if entity_field is None:
        raise ValueError("expected_entities requires entity_field")
    _reject_duplicates("expected entity", expected)


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects repeated keys, which PyYAML would silently overwrite."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        seen: set[Hashable] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if isinstance(key, Hashable):
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"duplicate key {key!r}", key_node.start_mark
                    )
                seen.add(key)
        return super().construct_mapping(node, deep)


def load_contract(path: Path) -> Contract:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ContractError(f"{path}: cannot read contract: {exc}") from exc
    try:
        # _UniqueKeyLoader extends SafeLoader, so no arbitrary objects can be constructed.
        raw = yaml.load(text, Loader=_UniqueKeyLoader)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ContractError(f"{path}: invalid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ContractError(f"{path}: expected a mapping at the top level")
    try:
        return Contract.model_validate(raw)
    except ValidationError as exc:
        lines = [f"{path}: {exc.error_count()} validation error(s)"]
        for error in exc.errors(include_url=False):
            location = ".".join(str(part) for part in error["loc"]) or "contract"
            lines.append(f"  - {location}: {error['msg']}")
        raise ContractError("\n".join(lines)) from exc
