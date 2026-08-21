"""Phase 3 extraction: fetch each surviving article's page and pull full
body text, backfilling byline/published_at from page metadata where the
RSS/HTML-fallback ingestion couldn't provide them.

Raw HTML is cached to disk (data/html_cache/) so re-running or debugging
extraction logic never re-hits the network for a URL already seen.

After a successful extraction, byline is (re)classified using the same
logic as filter.py — this is where the wire_body_patterns check (dateline
in body text) actually gets to run, and where an article whose byline_raw
was NULL at fetch time but turns out to be wire copy gets caught and
dropped, per BUILD_PLAN.md's "drop wire content that slipped past the
byline check" rule.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import trafilatura
from bs4 import BeautifulSoup

from src import db
from src.filter import classify_byline, load_byline_patterns
from src.http_client import get

CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "html_cache"
FAILURES_LOG = Path(__file__).resolve().parent.parent / "data" / "extract_failures.log"

MIN_BODY_CHARS = 200

# Generic fallback selectors, tried in order, when trafilatura returns too
# little text. Not outlet-specific yet: trafilatura handled every outlet in
# the initial real-data test (see BUILD_PLAN.md Phase 3 acceptance note),
# so per-outlet CSS selectors weren't needed. Kept as a safety net.
FALLBACK_SELECTORS = [
    "article",
    '[itemprop="articleBody"]',
    ".article-content",
    ".article-details",
    ".content-details",
    ".post-content",
    ".story-content",
    ".single-post-content",
    "div.content",
]


def _cache_path(url: str) -> Path:
    return CACHE_DIR / f"{db.url_hash(url)}.html"


def fetch_html(url: str, client: httpx.Client) -> str | None:
    path = _cache_path(url)
    if path.exists():
        return path.read_text(encoding="utf-8", errors="replace")

    resp = get(url, client=client)
    if resp is None or resp.status_code != 200:
        return None

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(resp.text, encoding="utf-8")
    return resp.text


def _fallback_extract(html: str) -> str | None:
    soup = BeautifulSoup(html, "lxml")
    for selector in FALLBACK_SELECTORS:
        node = soup.select_one(selector)
        if node:
            text = node.get_text(separator="\n", strip=True)
            if len(text) >= MIN_BODY_CHARS:
                return text
    return None


def extract_body(html: str, url: str) -> dict:
    """Returns {text, word_count, author, published_at} or {} on failure."""
    raw = trafilatura.extract(
        html,
        url=url,
        include_comments=False,
        include_tables=True,
        output_format="json",
        with_metadata=True,
    )
    text = None
    author = None
    published_at = None

    if raw:
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            meta = {}
        candidate = meta.get("text")
        if candidate and len(candidate) >= MIN_BODY_CHARS:
            text = candidate
            author = meta.get("author")
            date_str = meta.get("date")
            if date_str:
                try:
                    parsed = datetime.fromisoformat(date_str)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    published_at = parsed.isoformat()
                except ValueError:
                    published_at = None

    if text is None:
        text = _fallback_extract(html)

    if text is None:
        return {}

    return {
        "text": text,
        "word_count": len(text.split()),
        "author": author,
        "published_at": published_at,
    }


def process_article(row, conn, client: httpx.Client, byline_patterns) -> str:
    """Returns 'extracted', 'failed', or 'wire' for counting."""
    html = fetch_html(row["url"], client)
    if html is None:
        conn.execute(
            "UPDATE articles SET status = 'failed', reject_reason = 'fetch_failed' WHERE id = ?",
            (row["id"],),
        )
        with open(FAILURES_LOG, "a", encoding="utf-8") as f:
            f.write(f"fetch_failed\t{row['outlet']}\t{row['url']}\n")
        return "failed"

    result = extract_body(html, row["url"])
    if not result:
        conn.execute(
            "UPDATE articles SET status = 'failed', reject_reason = 'extraction_failed' WHERE id = ?",
            (row["id"],),
        )
        with open(FAILURES_LOG, "a", encoding="utf-8") as f:
            f.write(f"extraction_failed\t{row['outlet']}\t{row['url']}\n")
        return "failed"

    byline_raw = row["byline_raw"] or result["author"]
    published_at = row["published_at"] or result["published_at"]
    byline_class = classify_byline(byline_raw, result["text"], byline_patterns)

    if byline_class == "wire":
        conn.execute(
            """UPDATE articles SET body_text = ?, word_count = ?, byline_raw = ?,
               byline_class = 'wire', published_at = ?, status = 'filtered_out',
               reject_reason = 'wire' WHERE id = ?""",
            (result["text"], result["word_count"], byline_raw, published_at, row["id"]),
        )
        return "wire"

    conn.execute(
        """UPDATE articles SET body_text = ?, word_count = ?, byline_raw = ?,
           byline_class = ?, published_at = ?, status = 'extracted' WHERE id = ?""",
        (result["text"], result["word_count"], byline_raw, byline_class, published_at, row["id"]),
    )
    return "extracted"


def reclassify_extracted() -> dict[str, int]:
    """Re-run byline classification against already-extracted rows using
    the current bylines.yaml, no network calls. For when a config change
    (a new wire/press-release pattern) should apply retroactively."""
    byline_patterns = load_byline_patterns()
    counts = {"reclassified_to_wire": 0, "unchanged": 0}

    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, byline_raw, body_text, byline_class FROM articles WHERE status = 'extracted'"
        ).fetchall()
        for row in rows:
            new_class = classify_byline(row["byline_raw"], row["body_text"], byline_patterns)
            if new_class == "wire":
                conn.execute(
                    "UPDATE articles SET byline_class = 'wire', status = 'filtered_out', reject_reason = 'wire' WHERE id = ?",
                    (row["id"],),
                )
                counts["reclassified_to_wire"] += 1
            elif new_class != row["byline_class"]:
                conn.execute("UPDATE articles SET byline_class = ? WHERE id = ?", (new_class, row["id"]))
                counts["unchanged"] += 1
            else:
                counts["unchanged"] += 1

    return counts


def run_extract(limit: int | None = None) -> dict[str, int]:
    counts = {"extracted": 0, "failed": 0, "wire": 0}
    byline_patterns = load_byline_patterns()

    with db.get_conn() as conn, httpx.Client(follow_redirects=True, timeout=20.0) as client:
        query = "SELECT * FROM articles WHERE status = 'new'"
        if limit:
            query += f" LIMIT {int(limit)}"
        rows = conn.execute(query).fetchall()

        for i, row in enumerate(rows, 1):
            outcome = process_article(row, conn, client, byline_patterns)
            counts[outcome] += 1
            if i % 25 == 0:
                conn.commit()
                print(f"  ... {i}/{len(rows)}", file=sys.stderr)

    return counts


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.extract")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Extract body text for every status='new' article.")
    run.add_argument("--limit", type=int, default=None)
    sub.add_parser("stats", help="Print extraction status breakdown and success rate.")
    sub.add_parser("reclassify", help="Re-run byline classification on already-extracted rows (no network calls).")
    args = parser.parse_args()

    if args.command == "run":
        counts = run_extract(limit=args.limit)
        for k, v in counts.items():
            print(f"{k:<12} {v}")
    elif args.command == "reclassify":
        counts = reclassify_extracted()
        for k, v in counts.items():
            print(f"{k:<22} {v}")
    elif args.command == "stats":
        with db.get_conn() as conn:
            total_new_or_done = conn.execute(
                "SELECT COUNT(*) FROM articles WHERE status IN ('extracted','failed')"
            ).fetchone()[0]
            extracted = conn.execute("SELECT COUNT(*) FROM articles WHERE status = 'extracted'").fetchone()[0]
            rate = (extracted / total_new_or_done * 100) if total_new_or_done else 0.0
            print(f"extracted: {extracted}/{total_new_or_done} ({rate:.1f}%)")
            print("failure reasons:")
            for row in conn.execute(
                "SELECT reject_reason, COUNT(*) AS n FROM articles WHERE status = 'failed' GROUP BY reject_reason"
            ):
                print(f"  {row['reject_reason']:<20} {row['n']}")


if __name__ == "__main__":
    raise SystemExit(_cli())
