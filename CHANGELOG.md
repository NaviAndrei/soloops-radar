# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `ops-contract.yaml` schema version 1 with strict validation.
- Read-only freshness checks for JSONL and SQLite, overall or per entity.
- Detection of jobs and notification channels with more than one active owner.
- Incident episodes with an event timeline and a deduplicated notification outbox.
- `soloops validate`, `soloops check` and `soloops report` commands.
- Static dark-mode HTML report.
- `soloops import-actions` and an optional `github_actions` contract section: read-only
  import of the latest GitHub Actions run per workflow, shown in the report.
- Optional `github_actions.max_success_age_hours`: a workflow without a recent successful
  run opens an incident, and recovers on the next success.
- CI workflow running the four quality gates on Linux and Windows.

### Changed

- State database schema version 3. `soloops check` or `soloops import-actions` upgrades an
  existing database; `soloops report` asks for that first.
- The report shows "No active incidents" instead of "Healthy", because a failed workflow
  does not open an incident yet.
