# SoloOps Radar

Local-first, read-only monitor that checks whether personal automations still produce
**useful output**, not just whether their jobs exited with code 0.

Phase 1 covers contract validation, JSONL and SQLite freshness, runtime ownership
conflicts, incident history and a static HTML report. Phase 2 adds a read-only import of
GitHub Actions runs.

## Quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```shell
uv sync
uv run python examples/seed_demo.py
uv run soloops validate examples/bf-price-monitor.ops-contract.yaml
uv run soloops check examples/bf-price-monitor.ops-contract.yaml --db radar.db
uv run soloops report --db radar.db --out report.html
```

The demo raises two incidents: `emag` runs but has parsed 0 products for nine days, and
two active runtimes own the same Telegram bot.

## Contract

See [the example contract](examples/bf-price-monitor.ops-contract.yaml). Unknown and
duplicate keys are errors.

| Check field | Meaning |
|---|---|
| `kind` | `jsonl_freshness` or `sqlite_freshness` |
| `path` | Source file, relative to the contract file |
| `table` | SQLite only: table or view to read |
| `timestamp_field` | JSON key or column with ISO-8601 text; UTC when it has no offset |
| `max_age_hours` | Maximum age of the last useful record |
| `entity_field` | Optional: evaluate each value of this field separately |
| `expected_entities` | Optional: evaluate exactly these entities, even if they never appear |
| `filter_positive_field` | Optional: only records where this number is above 0 are useful |
| `where_positive_column` | SQLite name for the same filter |

Without `expected_entities`, entities are discovered from the data. An entity that
disappears from the source is then no longer checked, so list the ones you depend on.

## GitHub Actions

```yaml
github_actions:
  repo: owner/name
  workflows: [monitor.yml]
  max_success_age_hours: 30  # optional
```

```shell
uv run soloops import-actions ops-contract.yaml --db radar.db
```

Stores the latest run of each workflow: result, trigger, start, duration and link. It covers
every trigger and branch, so a workflow that also runs on pull requests may show one of those.

- Only `GET` requests are sent. `check` and `report` stay offline.
- Public repositories need no token. For private ones, set `GITHUB_TOKEN` to a fine-grained
  token with read-only Actions permission. It is never stored or printed.
- If a workflow cannot be read, its previous run is kept, the others are still imported and
  the command exits 1. The report shows when each run was imported.
- Duration is approximate: it ends at the last update GitHub reports for the run.
- With `max_success_age_hours`, a workflow without a successful run started in that time
  opens one incident, whether it failed or stopped running. It recovers on the next success.
  The limit applies to every listed workflow and counts success on any branch or trigger.
- It is evaluated only when `import-actions` runs. If GitHub cannot be read, the incident
  keeps its state.
- Without the limit, a failed workflow is shown in the report but opens no incident.

## Behavior

- **Last run** is the newest valid record; **last useful data** is the newest one that
  also passes the positive filter.
- An incident is identified by `project:check:entity`. Each outage is a separate episode
  and queues one `incident_opened` and one `incident_recovered` notification.
- An unreadable source opens one `@source` incident. Its entity incidents keep their state.
- An open freshness incident that is no longer evaluated stays open and is flagged.
- Malformed records and those more than 5 minutes in the future are ignored and counted.
- `check` exits 0 when it completes, even with active incidents, and 1 on errors.
- Notifications are only stored in `notification_outbox`; nothing is sent yet.

Monitored files are never modified, and SQLite sources are opened with `mode=ro`. For a
source in WAL mode, SQLite itself may create `-shm` and `-wal` files next to it.
Keep `radar.db` on a local disk, outside synced folders such as OneDrive.

## Development

```shell
uv run pytest -v
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src/
```

CI runs the same four commands on every pull request and on pushes to `main`.
