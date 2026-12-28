"""Create demo data for bf-price-monitor.ops-contract.yaml.

Scenario: emag has been quarantined for nine days, so its runs finish but parse
0 products. flanco and pcgarage stay healthy.
"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

STORES = ("emag", "flanco", "pcgarage")


def seed(directory: Path, now: datetime) -> None:
    """Write twelve days of twice-daily runs, the latest one two hours before ``now``."""
    directory.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, object]] = []
    prices: list[tuple[str, str, float]] = []
    for step in reversed(range(24)):
        finished = now - timedelta(hours=2 + 12 * step)
        for store in STORES:
            quarantined = store == "emag" and now - finished < timedelta(days=9)
            runs.append(
                {
                    "finished_at": finished.isoformat(),
                    "store": store,
                    "status": "quarantined" if quarantined else "ok",
                    "products_parsed": 0 if quarantined else 40,
                }
            )
            if not quarantined:
                prices.append((finished.isoformat(), store, 1999.99))

    text = "".join(json.dumps(run) + "\n" for run in runs)
    (directory / "site_runs.jsonl").write_text(text, encoding="utf-8")
    with closing(sqlite3.connect(directory / "observations.db")) as connection:
        connection.execute("DROP TABLE IF EXISTS price_observations")
        connection.execute(
            "CREATE TABLE price_observations (observed_at TEXT, store TEXT, price_ron REAL)"
        )
        connection.executemany("INSERT INTO price_observations VALUES (?, ?, ?)", prices)
        connection.commit()


if __name__ == "__main__":
    target = Path(__file__).parent / "data"
    seed(target, datetime.now(UTC))
    print(f"Demo data written to {target}")
