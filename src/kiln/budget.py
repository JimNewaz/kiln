"""Spending across all of today's Kiln jobs (every project), for the daily limit.

Spend is the model usage Claude Code reports for each agent run. On a
subscription that's usage of the plan, not money billed per call; the limit
keeps a runaway day from eating the whole plan.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, time
from pathlib import Path

from kiln.paths import data_home


def _today_start_utc() -> str:
    local_midnight = datetime.combine(datetime.now().astimezone().date(), time(0),
                                      tzinfo=datetime.now().astimezone().tzinfo)  # fmt: skip
    return local_midnight.astimezone(UTC).isoformat(timespec="milliseconds")


def _spent_in(db: Path, since: str) -> float:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return 0.0
    try:
        row = con.execute(
            "SELECT COALESCE(SUM(json_extract(data, '$.cost_usd')), 0) FROM events "
            "WHERE kind = 'agent.finish' AND ts >= ?",
            (since,),
        ).fetchone()
        return float(row[0] or 0)
    except sqlite3.Error:
        return 0.0
    finally:
        con.close()


def spent_today() -> float:
    """Model usage (in dollars) of every agent run today, across all projects."""
    since = _today_start_utc()
    return sum(_spent_in(db, since) for db in (data_home() / "repos").glob("*/state.db"))
