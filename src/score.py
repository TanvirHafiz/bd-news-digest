"""Phase 5 scoring and lane assignment.

score = coverage * event_penalty * (0.6 + 0.4 * prominence) * recency + persistence

Two terms in that formula need a judgment call because the data to compute
them literally as BUILD_PLAN.md describes doesn't exist yet:

- prominence needs feed_length (item count in the feed/page at fetch time).
  The schema only stores feed_position, not feed_length — nothing captured
  it at ingest time. Approximated with a fixed ASSUMED_FEED_LENGTH rather
  than a per-fetch value; see compute_prominence().

- persistence needs "cluster seen in 2+ collection cycles," which requires
  cluster identity to persist across pipeline runs. cluster.py currently
  does a full rebuild every run (documented there as a Phase-4
  simplification to revisit once Phase 9 automation exists), so there is
  no cross-run cluster identity to check yet. Approximated using the
  spread of member articles' first_seen timestamps as a proxy for having
  been picked up across separate fetch cycles; see compute_persistence().

Both are flagged inline. Revisit once Phase 9 gives this real multi-cycle
data to work with instead of a same-run proxy.
"""

from __future__ import annotations

import argparse
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from src import db
from src.cluster import current_dhaka_day
from src.filter import BYLINE_WEIGHTS

OUTLETS_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "outlets.yaml"

# --- Approximation constants (see module docstring) ---
ASSUMED_FEED_LENGTH = 50
PERSISTENCE_GAP_HOURS = 6  # roughly one fetch-cycle gap at the current 2x/day cadence
PERSISTENCE_BONUS = 0.15

RECENCY_HALF_LIFE_HOURS = 18
EVENT_DERIVED_PENALTY = 0.6

CONFIRMED_MIN_GROUPS = 3
EXCLUSIVE_MAX_GROUPS = 2
EXCLUSIVE_MIN_SIGNALS = 2  # of the 4 originality signals below — a judgment
                            # call filling a gap in BUILD_PLAN.md, which
                            # says "strong originality signals" without a
                            # threshold. Documented rather than guessed silently.
EXCLUSIVE_MIN_WORD_COUNT = 600
BRIEF_FLOOR_SCORE = 0.05

_DOC_DATA_RE = re.compile(
    r"\b(document|leaked|obtained by|according to data|records show|report shows|"
    r"data shows?|investigation found|internal memo|freedom of information)\b",
    re.IGNORECASE,
)
_SOURCE_ATTR_RE = re.compile(
    r"([A-Z][a-z]+(?:\s[A-Z][a-z]+){0,2})\s+(?:said|told|added|noted)"
    r"|(?:said|told reporters|noted)\s+([A-Z][a-z]+(?:\s[A-Z][a-z]+){0,2})"
)


def load_ownership_groups() -> dict[str, str]:
    with open(OUTLETS_CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    return {o["name"]: o["ownership_group"] for o in config["outlets"]}


def compute_coverage(members: list, ownership_groups: dict[str, str]) -> float:
    by_group: dict[str, float] = {}
    for m in members:
        group = ownership_groups.get(m["outlet"], m["outlet"])
        weight = BYLINE_WEIGHTS.get(m["byline_class"], 0.0)
        by_group[group] = max(by_group.get(group, 0.0), weight)
    return sum(by_group.values())


def compute_prominence(members: list) -> float:
    """Mean of (1 - feed_position / ASSUMED_FEED_LENGTH), clipped to
    [0, 1]. See module docstring for why this is an approximation."""
    values = []
    for m in members:
        pos = m["feed_position"] if m["feed_position"] is not None else ASSUMED_FEED_LENGTH
        values.append(max(0.0, min(1.0, 1 - pos / ASSUMED_FEED_LENGTH)))
    return sum(values) / len(values) if values else 0.0


def compute_recency(members: list) -> float:
    """Based on the most recently published member (freshest confirmation)."""
    now = datetime.now(timezone.utc)
    newest = max(datetime.fromisoformat(m["published_at"]) for m in members)
    hours = max(0.0, (now - newest).total_seconds() / 3600)
    return 0.5 ** (hours / RECENCY_HALF_LIFE_HOURS)


def compute_persistence(members: list) -> float:
    if len(members) < 2:
        return 0.0
    seen_times = [datetime.fromisoformat(m["first_seen"]) for m in members]
    spread_hours = (max(seen_times) - min(seen_times)).total_seconds() / 3600
    return PERSISTENCE_BONUS if spread_hours >= PERSISTENCE_GAP_HOURS else 0.0


def compute_score(members: list, event_derived: bool, ownership_groups: dict[str, str]) -> float:
    coverage = compute_coverage(members, ownership_groups)
    prominence = compute_prominence(members)
    recency = compute_recency(members)
    persistence = compute_persistence(members)
    event_penalty = EVENT_DERIVED_PENALTY if event_derived else 1.0
    return coverage * event_penalty * (0.6 + 0.4 * prominence) * recency + persistence


def originality_signals(members: list) -> tuple[int, dict]:
    """Returns (signal_count, detail) across the cluster's members."""
    has_named_or_staff = any(m["byline_class"] in ("named", "staff") for m in members)
    max_word_count = max((m["word_count"] or 0) for m in members)
    has_long_form = max_word_count >= EXCLUSIVE_MIN_WORD_COUNT
    has_doc_reference = any(_DOC_DATA_RE.search(m["body_text"] or "") for m in members)

    named_sources: set[str] = set()
    for m in members:
        for match in _SOURCE_ATTR_RE.finditer(m["body_text"] or ""):
            name = match.group(1) or match.group(2)
            if name:
                named_sources.add(name.strip())
    has_multi_source = len(named_sources) >= 3

    signals = {
        "named_byline": has_named_or_staff,
        "long_form": has_long_form,
        "doc_reference": has_doc_reference,
        "multi_source": has_multi_source,
    }
    return sum(signals.values()), signals


def assign_lane(members: list, ownership_groups: dict[str, str], score: float) -> str | None:
    groups = {ownership_groups.get(m["outlet"], m["outlet"]) for m in members}

    if len(groups) >= CONFIRMED_MIN_GROUPS:
        return "confirmed"

    if len(groups) <= EXCLUSIVE_MAX_GROUPS:
        signal_count, _ = originality_signals(members)
        if signal_count >= EXCLUSIVE_MIN_SIGNALS:
            return "exclusive"

    if score >= BRIEF_FLOOR_SCORE:
        return "brief"

    return None


def run() -> dict[str, int]:
    ownership_groups = load_ownership_groups()
    day = current_dhaka_day()
    counts = {"scored": 0, "confirmed": 0, "exclusive": 0, "brief": 0, "unranked": 0}

    with db.get_conn() as conn:
        clusters = conn.execute("SELECT id, event_derived FROM clusters WHERE day = ?", (day,)).fetchall()
        for c in clusters:
            members = conn.execute(
                """SELECT a.outlet, a.byline_class, a.feed_position, a.published_at,
                          a.first_seen, a.word_count, a.body_text
                   FROM cluster_members cm JOIN articles a ON a.id = cm.article_id
                   WHERE cm.cluster_id = ?""",
                (c["id"],),
            ).fetchall()
            if not members:
                continue

            score = compute_score(members, bool(c["event_derived"]), ownership_groups)
            lane = assign_lane(members, ownership_groups, score)

            conn.execute("UPDATE clusters SET score = ?, lane = ? WHERE id = ?", (score, lane, c["id"]))
            counts["scored"] += 1
            counts[lane if lane else "unranked"] += 1

    return counts


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.score")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Score and assign lanes to today's clusters.")
    report = sub.add_parser("report", help="Print today's clusters ranked by score.")
    report.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    if args.command == "run":
        counts = run()
        for k, v in counts.items():
            print(f"{k:<12} {v}")
    elif args.command == "report":
        day = current_dhaka_day()
        with db.get_conn() as conn:
            clusters = conn.execute(
                "SELECT id, lead_title, score, lane, event_derived FROM clusters WHERE day = ? AND score IS NOT NULL ORDER BY score DESC LIMIT ?",
                (day, args.limit),
            ).fetchall()
            for c in clusters:
                members = conn.execute(
                    """SELECT a.outlet FROM cluster_members cm JOIN articles a ON a.id = cm.article_id
                       WHERE cm.cluster_id = ?""",
                    (c["id"],),
                ).fetchall()
                outlets = ", ".join(sorted({m["outlet"] for m in members}))
                flag = " [EVENT]" if c["event_derived"] else ""
                print(f"{c['score']:.3f}  [{c['lane'] or '-':<10}]{flag}  {c['lead_title']}")
                print(f"          ({outlets})")


if __name__ == "__main__":
    raise SystemExit(_cli())
