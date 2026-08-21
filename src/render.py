"""Phase 8: parse output/md/{day}.md and render it to a single
self-contained HTML file.

Parses the actual .md file, not the database. BUILD_PLAN.md is explicit
that the Markdown file is "the human review checkpoint" and that "the
render step reads whatever is in the file, so hand edits survive" — if
this read from the DB instead, a human's manual corrections to the .md
(fixing a bad headline, deleting a wrongly-included story, reordering)
would be silently discarded. The parser below is intentionally coupled to
write_md.py's exact output format rather than being a general Markdown
parser, since that's the only format it ever needs to read.
"""

from __future__ import annotations

import argparse
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from jinja2 import Environment, FileSystemLoader

from src.cluster import current_dhaka_day

MD_DIR = Path(__file__).resolve().parent.parent / "output" / "md"
SITE_DIR = Path(__file__).resolve().parent.parent / "output" / "site"
TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


def _parse_links(line: str) -> list[dict]:
    return [{"outlet": outlet, "url": url} for outlet, url in _LINK_RE.findall(line)]


def parse_frontmatter(text: str) -> tuple[dict, str]:
    match = re.match(r"^---\n(.*?)\n---\n\n(.*)$", text, re.DOTALL)
    if not match:
        return {}, text
    return yaml.safe_load(match.group(1)) or {}, match.group(2)


def split_section(body: str, name: str) -> str | None:
    match = re.search(rf"^## {re.escape(name)}\s*\n(.*?)(?=\n## |\Z)", body, re.DOTALL | re.MULTILINE)
    return match.group(1).strip() if match else None


def split_story_blocks(section_text: str) -> list[str]:
    blocks = re.split(r"\n-{3,}\n+", section_text.strip())
    return [b.strip() for b in blocks if b.strip()]


def _format_timestamp(iso_str: str | None) -> str | None:
    """Renders as e.g. '19 Aug, 3:37pm' — no platform-specific strftime
    flags (%-d / %#d aren't portable across Windows vs. Linux/Mac), so the
    no-leading-zero day/hour is built manually instead."""
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return None
    dhaka = dt.astimezone(timezone(timedelta(hours=6)))
    hour_12 = dhaka.hour % 12 or 12
    am_pm = "am" if dhaka.hour < 12 else "pm"
    return f"{dhaka.day} {dhaka.strftime('%b')}, {hour_12}:{dhaka.minute:02d}{am_pm}"


def parse_confirmed_block(block: str) -> dict | None:
    header_m = re.match(r"^###\s+(?:(\d+)\.\s+)?(.+?)\s*\n", block)
    meta_m = re.search(
        r"score:\s*([\d.]+)\s*\|\s*sources:\s*(\d+)\s*\|\s*event_derived:\s*(true|false)"
        r"(?:\s*\|\s*published:\s*(\S+))?",
        block,
    )
    sources_m = re.search(r"\*\*Sources?:\*\*\s*(.+)$", block, re.MULTILINE)
    if not header_m or not meta_m or not sources_m:
        return None

    body_text = block[block.index(meta_m.group(0)) + len(meta_m.group(0)) : block.index(sources_m.group(0))]
    body_text = body_text.strip()

    return {
        "number": header_m.group(1),
        "headline": header_m.group(2).strip(),
        "score": float(meta_m.group(1)),
        "sources_count": int(meta_m.group(2)),
        "event_derived": meta_m.group(3) == "true",
        "timestamp": _format_timestamp(meta_m.group(4)),
        "body": body_text,
        "links": _parse_links(sources_m.group(1)),
    }


def parse_exclusive_block(block: str) -> dict | None:
    header_m = re.match(r"^###\s+(.+?)\s*\n", block)
    meta_m = re.search(
        r"^Only in (.+?)\s*\|\s*(.+?)\s*\|\s*([\d,]+|\?)\s*words(?:\s*\|\s*published:\s*(\S+))?",
        block,
        re.MULTILINE,
    )
    sources_m = re.search(r"\*\*Sources?:\*\*\s*(.+)$", block, re.MULTILINE)
    if not header_m or not meta_m or not sources_m:
        return None

    body_text = block[block.index(meta_m.group(0)) + len(meta_m.group(0)) : block.index(sources_m.group(0))]
    body_text = body_text.strip()

    return {
        "headline": header_m.group(1).strip(),
        "outlets": _BOLD_RE.findall(meta_m.group(1)),
        "byline_label": meta_m.group(2).strip(),
        "word_count": meta_m.group(3),
        "timestamp": _format_timestamp(meta_m.group(4)),
        "body": body_text,
        "links": _parse_links(sources_m.group(1)),
    }


def parse_brief_lines(section_text: str) -> list[dict]:
    items = []
    for line in section_text.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        line = line[2:]
        first_link = _LINK_RE.search(line)
        text = line[: first_link.start()].strip() if first_link else line.strip()
        items.append({"text": text, "links": _parse_links(line)})
    return items


def parse_digest(md_text: str) -> dict:
    frontmatter, body = parse_frontmatter(md_text)

    confirmed = []
    if (section := split_section(body, "Confirmed")) is not None:
        confirmed = [b for blk in split_story_blocks(section) if (b := parse_confirmed_block(blk))]

    exclusive = []
    if (section := split_section(body, "Exclusive")) is not None:
        exclusive = [b for blk in split_story_blocks(section) if (b := parse_exclusive_block(blk))]

    brief = []
    if (section := split_section(body, "In brief")) is not None:
        brief = parse_brief_lines(section)

    return {"frontmatter": frontmatter, "confirmed": confirmed, "exclusive": exclusive, "brief": brief}


def render_html(digest: dict, day: str) -> str:
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    template = env.get_template("index.html.j2")
    css = (TEMPLATES_DIR / "style.css").read_text(encoding="utf-8")

    all_outlets = sorted({
        o for story in digest["confirmed"] for o in [l["outlet"] for l in story["links"]]
    } | {
        o for story in digest["exclusive"] for o in story["outlets"]
    } | {
        o for item in digest["brief"] for o in [l["outlet"] for l in item["links"]]
    })

    yesterday = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    dateline = _dateline_fallback(day)

    # Edition number: how many days this archive actually has, not an
    # invented count — counts dated .md files, which is the real record of
    # how many digests have ever been produced.
    edition_number = len(list(MD_DIR.glob("????-??-??.md")))

    return template.render(
        css=css,
        day=day,
        yesterday=yesterday,
        dateline=dateline,
        edition_number=edition_number,
        frontmatter=digest["frontmatter"],
        confirmed=digest["confirmed"],
        exclusive=digest["exclusive"],
        brief=digest["brief"],
        outlets=all_outlets,
    )


def _dateline_fallback(day: str) -> str:
    """'%-d' (no leading-zero day) isn't portable across Windows vs.
    Linux/Mac strftime, so build the no-leading-zero day manually."""
    dt = datetime.strptime(day, "%Y-%m-%d")
    return f"{dt.strftime('%A, %B')} {dt.day}, {dt.year}"


def run(day: str | None = None) -> Path:
    day = day or current_dhaka_day()
    md_path = MD_DIR / f"{day}.md"
    if not md_path.exists():
        raise FileNotFoundError(f"No digest markdown for {day}: {md_path}")

    digest = parse_digest(md_path.read_text(encoding="utf-8"))
    html = render_html(digest, day)

    SITE_DIR.mkdir(parents=True, exist_ok=True)
    dated_path = SITE_DIR / f"{day}.html"
    dated_path.write_text(html, encoding="utf-8")
    (SITE_DIR / "index.html").write_text(html, encoding="utf-8")

    size_kb = len(html.encode("utf-8")) / 1024
    print(f"Wrote {dated_path} and index.html ({size_kb:.1f} KB)")
    return dated_path


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.render")
    parser.add_argument("--day", default=None, help="YYYY-MM-DD (Asia/Dhaka). Defaults to today.")
    args = parser.parse_args()
    run(day=args.day)


if __name__ == "__main__":
    _cli()
