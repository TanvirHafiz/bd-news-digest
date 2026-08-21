"""Phase 1 ingestion: poll every enabled feed, insert new articles.

Meant to run every 30 minutes via cron. Idempotent: re-polling costs nothing
because insert_article() no-ops on an existing url_hash.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import struct_time
from urllib.parse import urlsplit

import feedparser
import httpx
import yaml

from src import db
from src.http_client import get
from src.scrape_fallback import extract_article_links

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "outlets.yaml"
HEALTH_PATH = Path(__file__).resolve().parent.parent / "data" / "feed_health.json"

STALE_FEED_HOURS = 24


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _struct_to_iso(t: struct_time | None) -> str | None:
    if t is None:
        return None
    return datetime(*t[:6], tzinfo=timezone.utc).isoformat()


def _section_from_url(url: str) -> str | None:
    path = urlsplit(url).path.strip("/")
    return path.split("/")[0] if path else None


def load_outlets() -> list[dict]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    return [o for o in config["outlets"] if o.get("enabled", True)]


def load_health() -> dict:
    if HEALTH_PATH.exists():
        return json.loads(HEALTH_PATH.read_text(encoding="utf-8"))
    return {}


def save_health(health: dict) -> None:
    HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    HEALTH_PATH.write_text(json.dumps(health, indent=2), encoding="utf-8")


def poll_outlet_rss(outlet: dict, conn, client: httpx.Client) -> int:
    resp = get(outlet["rss_url"], client=client)
    if resp is None or resp.status_code != 200:
        print(f"WARNING: could not fetch feed for {outlet['name']} ({outlet['rss_url']})", file=sys.stderr)
        return 0

    parsed = feedparser.parse(resp.content)
    new_count = 0
    for position, entry in enumerate(parsed.entries):
        url = entry.get("link")
        title = entry.get("title")
        if not url or not title:
            continue
        published = _struct_to_iso(entry.get("published_parsed") or entry.get("updated_parsed"))
        row_id = db.insert_article(
            conn,
            url=url,
            outlet=outlet["name"],
            title=title,
            byline_raw=entry.get("author"),
            byline_class=None,
            section=_section_from_url(url),
            published_at=published,
            first_seen=_now_iso(),
            feed_position=position,
            body_text=None,
            word_count=None,
            status="new",
            reject_reason=None,
        )
        if row_id is not None:
            new_count += 1
    return new_count


def poll_outlet_html(outlet: dict, conn, client: httpx.Client) -> int:
    """Fallback path for outlets with no usable RSS feed: scrape article
    links off the homepage. See src/scrape_fallback.py for the heuristic
    and its known limitations (no publish date, imperfect recall)."""
    homepage = outlet["homepage"]
    resp = get(homepage, client=client)
    if resp is None or resp.status_code != 200:
        print(f"WARNING: could not fetch homepage for {outlet['name']} ({homepage})", file=sys.stderr)
        return 0

    links = extract_article_links(resp.text, homepage)
    new_count = 0
    for position, (url, title) in enumerate(links):
        row_id = db.insert_article(
            conn,
            url=url,
            outlet=outlet["name"],
            title=title,
            byline_raw=None,
            byline_class=None,
            section=_section_from_url(url),
            published_at=None,
            first_seen=_now_iso(),
            feed_position=position,
            body_text=None,
            word_count=None,
            status="new",
            reject_reason=None,
        )
        if row_id is not None:
            new_count += 1
    return new_count


def poll_outlet(outlet: dict, conn, client: httpx.Client) -> int:
    if outlet.get("rss_url"):
        return poll_outlet_rss(outlet, conn, client)
    return poll_outlet_html(outlet, conn, client)


def main() -> int:
    outlets = load_outlets()
    if not outlets:
        print("No enabled outlets in config/outlets.yaml.", file=sys.stderr)
        return 1

    health = load_health()
    now = datetime.now(timezone.utc)
    any_stale = False

    with db.get_conn() as conn, httpx.Client(follow_redirects=True, timeout=15.0) as client:
        for outlet in outlets:
            name = outlet["name"]
            new_count = poll_outlet(outlet, conn, client)
            print(f"{name}: {new_count} new article(s)")

            state = health.setdefault(name, {"last_new_item_at": now.isoformat()})
            if new_count > 0:
                state["last_new_item_at"] = now.isoformat()
            else:
                last = datetime.fromisoformat(state["last_new_item_at"])
                stale_hours = (now - last).total_seconds() / 3600
                if stale_hours >= STALE_FEED_HOURS:
                    any_stale = True
                    source = outlet.get("rss_url") or outlet["homepage"]
                    print(
                        f"ALERT: {name} feed has produced zero new items for "
                        f"{stale_hours:.1f}h. It may be dead. Check {source}",
                        file=sys.stderr,
                    )

    save_health(health)
    return 1 if any_stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
