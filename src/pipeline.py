"""Phase 9 orchestrator: runs every phase in sequence and produces a
finished HTML digest in one command.

Resumability note: each phase already manages its own DB commits and is
independently idempotent (fetch dedups on url_hash, filter/extract only
touch status='new' rows, cluster/score rebuild the current day fresh,
summarize INSERT-OR-REPLACEs per cluster). That means a crash in a later
phase can't corrupt or lose earlier phases' already-committed work — the
"must not lose phases 1-5 on a phase 6 crash" requirement in BUILD_PLAN.md
falls out of that design for free, without pipeline.py needing its own
checkpointing. Re-running the whole pipeline after a mid-run failure just
redoes the (cheap, idempotent) early phases and continues past whatever
already succeeded.

Alerting: BUILD_PLAN.md calls out fewer-than-5-confirmed-stories as a
silent-degradation risk worth surfacing loudly. Checked after score.py
runs and written to data/pipeline_alerts.log alongside a loud stderr print
(the same pattern fetch.py already uses for stale feeds).
"""

from __future__ import annotations

import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

from src import cluster, db, extract, fetch, filter as filter_mod, publish, render, score, summarize, write_md

ALERTS_LOG = Path(__file__).resolve().parent.parent / "data" / "pipeline_alerts.log"
MIN_CONFIRMED_STORIES = 5


def _log_alert(message: str) -> None:
    print(f"ALERT: {message}", file=sys.stderr)
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(ALERTS_LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now(timezone.utc).isoformat()}\t{message}\n")


def _run_phase(name: str, func) -> object | None:
    print(f"\n=== {name} ===")
    try:
        result = func()
        print(f"{name}: {result}")
        return result
    except Exception as e:
        _log_alert(f"{name} phase crashed: {e}")
        traceback.print_exc()
        return None


def run_pipeline(day: str | None = None) -> None:
    day = day or cluster.current_dhaka_day()

    _run_phase("fetch", fetch.main)

    def _filter_step():
        with db.get_conn() as conn:
            return filter_mod.run_filter(conn)

    _run_phase("filter", _filter_step)
    _run_phase("extract", extract.run_extract)
    _run_phase("cluster", cluster.run)
    score_counts = _run_phase("score", score.run)
    _run_phase("summarize", summarize.run)
    _run_phase("write_md", lambda: write_md.run(day=day))
    _run_phase("render", lambda: render.run(day=day))
    _run_phase("publish", lambda: publish.publish(day))

    if score_counts is not None and score_counts.get("confirmed", 0) < MIN_CONFIRMED_STORIES:
        _log_alert(
            f"Only {score_counts.get('confirmed', 0)} confirmed stories today "
            f"(floor: {MIN_CONFIRMED_STORIES}). Coverage may be thin or a feed may be degraded — "
            f"check data/fetch_run.log for stale-feed warnings."
        )

    print(f"\nPipeline finished for {day}.")


def _cli() -> None:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m src.pipeline")
    parser.add_argument("--day", default=None, help="YYYY-MM-DD (Asia/Dhaka). Defaults to today.")
    args = parser.parse_args()
    run_pipeline(day=args.day)


if __name__ == "__main__":
    _cli()
