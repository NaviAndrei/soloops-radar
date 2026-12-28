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
- CI workflow running the four quality gates on Linux and Windows.
