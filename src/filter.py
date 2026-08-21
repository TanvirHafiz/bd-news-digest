"""Phase 2 filtering: two independent gates applied to every 'new' article.

Gate A (section): keep/reject based on config/outlets.yaml's section_rules,
with a carve-out for Bangladesh-interest stories filed under an excluded
section (e.g. remittances filed under /world/).

Gate B (byline): classify wire / staff / desk / named per
config/bylines.yaml. Wire content is dropped outright — it's the load-bearing
assumption behind the whole "coverage by independent newsrooms" premise.

Known current limitation: byline_raw is only populated for outlets whose
RSS feed includes an <author> tag (currently just Daily Waadaa) or for
articles that have already been through Phase 3 extraction (not yet run
for most of the dataset). Everything else has byline_raw = NULL, which per
BUILD_PLAN.md classifies as 'desk' (weight 0.5) — a deliberate placeholder,
not a bug. Re-running this filter after extract.py exists will sharpen a
lot of these to 'staff' or 'named'.

Only rejects flip status to 'filtered_out'; accepted articles are left at
status='new' for extract.py to pick up. Safe to re-run: already-rejected
rows are skipped.
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

import yaml

from src import db

OUTLETS_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "outlets.yaml"
BYLINES_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "bylines.yaml"
AUDIT_CSV_PATH = Path(__file__).resolve().parent.parent / "output" / "filter_audit.csv"

BYLINE_WEIGHTS = {"wire": 0.0, "staff": 1.0, "desk": 0.5, "named": 1.0, "unknown": 0.0}


def load_section_rules() -> tuple[list[str], list[str], list[str]]:
    with open(OUTLETS_CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    rules = config["section_rules"]
    return (
        [k.lower() for k in rules["include"]],
        [k.lower() for k in rules["exclude"]],
        [k.lower() for k in config["bd_interest_keywords"]],
    )


def load_byline_patterns() -> dict[str, list[re.Pattern]]:
    with open(BYLINES_CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    return {
        "wire": [re.compile(p, re.IGNORECASE) for p in config["wire"]],
        "staff": [re.compile(p, re.IGNORECASE) for p in config["staff"]],
        "desk": [re.compile(p, re.IGNORECASE) for p in config["desk"]],
        "wire_body": [re.compile(p, re.IGNORECASE) for p in config["wire_body_patterns"]],
    }


def classify_byline(
    byline_raw: str | None, body_text: str | None, patterns: dict[str, list[re.Pattern]]
) -> str:
    """Returns one of: wire | staff | desk | named. Order per BUILD_PLAN.md:
    wire first (drops even if it also matches staff), then staff, then desk.
    A name matching nothing = named. Empty byline = desk."""
    if byline_raw:
        if any(p.search(byline_raw) for p in patterns["wire"]):
            return "wire"
        if any(p.search(byline_raw) for p in patterns["staff"]):
            return "staff"
        if any(p.search(byline_raw) for p in patterns["desk"]):
            return "desk"
        cls = "named"
    else:
        cls = "desk"

    # Wire content that slipped past the byline check: leading agency
    # dateline or trailing agency credit in the body itself.
    if body_text and any(p.search(body_text) for p in patterns["wire_body"]):
        return "wire"

    return cls


def classify_section(
    url: str,
    title: str,
    byline_class: str,
    include_kw: list[str],
    exclude_kw: list[str],
    bd_interest_kw: list[str],
) -> tuple[str | None, bool, str | None]:
    """Returns (section_label, keep, reject_reason).

    Matches keywords against the URL's *category* segments only — every
    path segment except the last. The last segment is virtually always a
    slugified copy of the headline (free text), and scanning it produces
    false hits: e.g. a Bangladesh election story titled "World watching
    Bangladesh's ... election" slugifies to a path containing the word
    "world", which is not a /world/ section, it's a coincidence of the
    headline (caught in a 2026-08-20 audit)."""
    from urllib.parse import urlsplit

    segments = [s for s in urlsplit(url).path.lower().split("/") if s]
    category_path = "/" + "/".join(segments[:-1]) + "/" if len(segments) > 1 else "/"
    title_lower = (title or "").lower()

    include_hit = next((kw for kw in include_kw if kw in category_path), None)
    exclude_hit = next((kw for kw in exclude_kw if kw in category_path), None)

    if exclude_hit:
        # bd_interest carve-out: staff byline + a Bangladesh-interest
        # keyword in the title survives an otherwise-excluded section.
        if byline_class == "staff" and any(kw in title_lower for kw in bd_interest_kw):
            return "bd_interest", True, None
        return None, False, "section_excluded"

    if include_hit:
        return include_hit, True, None

    return None, False, "section_unmatched"


def run_filter(conn) -> dict[str, int]:
    include_kw, exclude_kw, bd_interest_kw = load_section_rules()
    byline_patterns = load_byline_patterns()

    counts = {"processed": 0, "kept": 0, "wire": 0, "section_excluded": 0, "section_unmatched": 0}

    rows = conn.execute(
        "SELECT id, url, title, byline_raw, body_text FROM articles WHERE status = 'new'"
    ).fetchall()

    for row in rows:
        counts["processed"] += 1
        byline_class = classify_byline(row["byline_raw"], row["body_text"], byline_patterns)

        if byline_class == "wire":
            conn.execute(
                "UPDATE articles SET byline_class = ?, status = 'filtered_out', reject_reason = 'wire' WHERE id = ?",
                (byline_class, row["id"]),
            )
            counts["wire"] += 1
            continue

        section_label, keep, reject_reason = classify_section(
            row["url"], row["title"], byline_class, include_kw, exclude_kw, bd_interest_kw
        )

        if keep:
            conn.execute(
                "UPDATE articles SET byline_class = ?, section = ? WHERE id = ?",
                (byline_class, section_label, row["id"]),
            )
            counts["kept"] += 1
        else:
            conn.execute(
                "UPDATE articles SET byline_class = ?, status = 'filtered_out', reject_reason = ? WHERE id = ?",
                (byline_class, reject_reason, row["id"]),
            )
            counts[reject_reason] = counts.get(reject_reason, 0) + 1

    return counts


def reset_filtered(conn) -> int:
    """Set every filtered_out row back to 'new' so a rule change (e.g. a
    tuned section_rules keyword) gets applied on the next `run`. Intended
    for the audit-and-tune loop, not routine use."""
    cur = conn.execute(
        "UPDATE articles SET status = 'new', reject_reason = NULL WHERE status = 'filtered_out'"
    )
    return cur.rowcount


def write_audit_csv(conn, limit: int = 300) -> int:
    AUDIT_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    rows = conn.execute(
        """SELECT outlet, title, url, byline_raw, byline_class, section, status, reject_reason
           FROM articles ORDER BY RANDOM() LIMIT ?""",
        (limit,),
    ).fetchall()
    with open(AUDIT_CSV_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(rows[0].keys() if rows else [])
        for row in rows:
            writer.writerow(tuple(row))
    return len(rows)


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.filter")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Classify and filter every status='new' article.")
    sub.add_parser("stats", help="Print byline_class and reject_reason breakdowns.")
    sub.add_parser("reset", help="Move every filtered_out row back to 'new' for reprocessing after a rule change.")
    audit = sub.add_parser("audit", help="Export a random sample to output/filter_audit.csv for hand review.")
    audit.add_argument("--limit", type=int, default=300)
    args = parser.parse_args()

    with db.get_conn() as conn:
        if args.command == "run":
            counts = run_filter(conn)
            for k, v in counts.items():
                print(f"{k:<20} {v}")
        elif args.command == "stats":
            print("byline_class:")
            for row in conn.execute("SELECT byline_class, COUNT(*) AS n FROM articles GROUP BY byline_class ORDER BY n DESC"):
                print(f"  {row['byline_class'] or '(null)':<12} {row['n']}")
            print("reject_reason:")
            for row in conn.execute("SELECT reject_reason, COUNT(*) AS n FROM articles WHERE reject_reason IS NOT NULL GROUP BY reject_reason ORDER BY n DESC"):
                print(f"  {row['reject_reason']:<20} {row['n']}")
            print("status:")
            for row in conn.execute("SELECT status, COUNT(*) AS n FROM articles GROUP BY status ORDER BY n DESC"):
                print(f"  {row['status']:<15} {row['n']}")
        elif args.command == "reset":
            n = reset_filtered(conn)
            print(f"Reset {n} row(s) to status='new'.")
        elif args.command == "audit":
            n = write_audit_csv(conn, limit=args.limit)
            print(f"Wrote {n} rows to {AUDIT_CSV_PATH}")


if __name__ == "__main__":
    raise SystemExit(_cli())
