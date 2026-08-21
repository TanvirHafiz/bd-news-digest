"""Phase 7: render today's scored/summarized clusters to a Markdown file —
the human review checkpoint. BUILD_PLAN.md is explicit that this file
should be read and hand-edited before rendering, and that render.py must
read whatever is in the file so those edits survive. This module only
produces the first draft.

Confirmed and exclusive items use the LLM-written summary from Phase 6.
Brief items intentionally don't — brief-lane clusters never went through
summarize.py, so their entry is the original (un-abridged) headline text.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src import db
from src.cluster import current_dhaka_day
from src.summarize import load_default_model

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "output" / "md"
DHAKA_OFFSET = timedelta(hours=6)

BYLINE_LABELS = {"staff": "staff byline", "named": "named byline", "desk": "desk byline"}


def _dhaka_now_iso() -> str:
    dhaka_time = datetime.now(timezone.utc) + DHAKA_OFFSET
    return dhaka_time.replace(tzinfo=timezone(DHAKA_OFFSET), microsecond=0).isoformat()


def _fetch_members(conn, cluster_id: int) -> list:
    return conn.execute(
        """SELECT a.outlet, a.url, a.title, a.byline_class, a.word_count, a.published_at
           FROM cluster_members cm JOIN articles a ON a.id = cm.article_id
           WHERE cm.cluster_id = ? ORDER BY a.feed_position""",
        (cluster_id,),
    ).fetchall()


def _freshest_published(members: list) -> str:
    """Most recent member's published_at — render.py needs a per-story
    timestamp (BUILD_PLAN.md Phase 8: "headline, abridgement, source links
    row, timestamp") but the DB isn't consulted at render time, only this
    file, so it has to be carried through the Markdown."""
    return max(m["published_at"] for m in members)


def _lead_member(members: list, lead_title: str):
    for m in members:
        if m["title"] == lead_title:
            return m
    return members[0]


_NO_BODY_NOTE = (
    "*Headline only: the generated summary could not be verified against source text "
    "and was withheld. See facts_json in the summaries table for what was extracted.*"
)


def render_confirmed(conn, cluster, index: int) -> str:
    members = _fetch_members(conn, cluster["id"])
    summary = conn.execute("SELECT headline, body FROM summaries WHERE cluster_id = ?", (cluster["id"],)).fetchone()
    if summary is None:
        return ""

    outlets = sorted({m["outlet"] for m in members})
    source_links = " | ".join(f"[{m['outlet']}]({m['url']})" for m in {m["outlet"]: m for m in members}.values())
    event_flag = "true" if cluster["event_derived"] else "false"
    body_text = summary["body"] or _NO_BODY_NOTE

    return (
        f"### {index}. {summary['headline']}\n"
        f"score: {cluster['score']:.2f} | sources: {len(outlets)} | event_derived: {event_flag} | "
        f"published: {_freshest_published(members)}\n\n"
        f"{body_text}\n\n"
        f"**Sources:** {source_links}\n"
    )


def render_exclusive(conn, cluster) -> str:
    members = _fetch_members(conn, cluster["id"])
    summary = conn.execute("SELECT headline, body FROM summaries WHERE cluster_id = ?", (cluster["id"],)).fetchone()
    if summary is None:
        return ""

    lead = _lead_member(members, cluster["lead_title"])
    outlets = sorted({m["outlet"] for m in members})
    bolded = [f"**{o}**" for o in outlets]
    outlets_str = " and ".join(bolded) if len(bolded) <= 2 else ", ".join(bolded)
    byline_label = BYLINE_LABELS.get(lead["byline_class"], lead["byline_class"] or "unknown byline")
    word_count = f"{lead['word_count']:,}" if lead["word_count"] else "?"

    source_label = "Source" if len(outlets) == 1 else "Sources"
    source_links = " | ".join(f"[{m['outlet']}]({m['url']})" for m in {m["outlet"]: m for m in members}.values())
    body_text = summary["body"] or _NO_BODY_NOTE

    return (
        f"### {summary['headline']}\n"
        f"Only in {outlets_str} | {byline_label} | {word_count} words | "
        f"published: {_freshest_published(members)}\n\n"
        f"{body_text}\n\n"
        f"**{source_label}:** {source_links}\n"
    )


def render_brief(conn, cluster) -> str:
    members = _fetch_members(conn, cluster["id"])
    links = ", ".join(f"[{m['outlet']}]({m['url']})" for m in {m["outlet"]: m for m in members}.values())
    title = cluster["lead_title"] or ""
    separator = "" if title.endswith((".", "!", "?")) else "."
    return f"- {title}{separator} {links}"


def build_markdown(day: str) -> tuple[str, int]:
    with db.get_conn() as conn:
        clusters = conn.execute(
            """SELECT id, lead_title, score, lane, event_derived FROM clusters
               WHERE day = ? AND lane IS NOT NULL ORDER BY
               CASE lane WHEN 'confirmed' THEN 0 WHEN 'exclusive' THEN 1 ELSE 2 END, score DESC""",
            (day,),
        ).fetchall()

        confirmed = [c for c in clusters if c["lane"] == "confirmed"]
        exclusive = [c for c in clusters if c["lane"] == "exclusive"]
        brief = [c for c in clusters if c["lane"] == "brief"]

        sections = []
        if confirmed:
            sections.append("## Confirmed\n")
            blocks = []
            for i, c in enumerate(confirmed, 1):
                block = render_confirmed(conn, c, i)
                if block:
                    blocks.append(block)
            sections.append("\n---\n\n".join(blocks))

        if exclusive:
            sections.append("\n## Exclusive\n")
            blocks = []
            for c in exclusive:
                block = render_exclusive(conn, c)
                if block:
                    blocks.append(block)
            sections.append("\n---\n\n".join(blocks))

        if brief:
            sections.append("\n## In brief\n")
            sections.append("\n".join(render_brief(conn, c) for c in brief))

        story_count = len(confirmed) + len(exclusive) + len(brief)
        model = load_default_model()

        frontmatter = (
            "---\n"
            f"date: {day}\n"
            f"generated_at: {_dhaka_now_iso()}\n"
            f"model: {model}\n"
            f"story_count: {story_count}\n"
            "---\n\n"
        )

        return frontmatter + "\n".join(sections) + "\n", story_count


def run(day: str | None = None) -> Path:
    day = day or current_dhaka_day()
    markdown, story_count = build_markdown(day)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = OUTPUT_DIR / f"{day}.md"
    out_path.write_text(markdown, encoding="utf-8")
    print(f"Wrote {out_path} ({story_count} stories)")
    return out_path


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.write_md")
    parser.add_argument("--day", default=None, help="YYYY-MM-DD (Asia/Dhaka). Defaults to today.")
    args = parser.parse_args()
    run(day=args.day)


if __name__ == "__main__":
    _cli()
