"""Phase 1 feed discovery.

Do NOT hardcode feed URLs from memory — they move, and this script is the
mechanism for finding the current ones. For each enabled outlet:

  1. Fetch the homepage, look for <link rel="alternate" type="application/rss+xml">
  2. If none, probe common fallback paths
  3. Validate each candidate with feedparser: needs >5 entries and a
     parseable published date on the first entry
  4. Write the first confirmed URL back into config/outlets.yaml

Run once, commit the result, then re-run monthly (or whenever fetch.py logs
a feed gone quiet for 24 hours).
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

import feedparser
import httpx
from bs4 import BeautifulSoup
from ruamel.yaml import YAML

from src.http_client import get

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "outlets.yaml"

FALLBACK_PATHS = ["/rss.xml", "/feed", "/rss", "/feeds/rss.xml", "/rss/rss.xml"]

MIN_ENTRIES = 5

# A feed structurally passing (parseable, enough entries) but whose newest
# item is older than this is a dead/abandoned artifact, not a live feed.
# This is the check that was originally missing here: it's what let two
# stale feeds (thedailystar.net/rss.xml, tbsnews.net/rss.xml — one with a
# newest item over 4 years old) get accepted as "confirmed" on first run.
MAX_NEWEST_ITEM_AGE = timedelta(days=7)


def find_link_tag_feed(homepage_html: str, homepage_url: str) -> str | None:
    soup = BeautifulSoup(homepage_html, "lxml")
    for link in soup.find_all("link", rel="alternate"):
        type_ = (link.get("type") or "").lower()
        if type_ in ("application/rss+xml", "application/atom+xml") and link.get("href"):
            return urljoin(homepage_url, link["href"])
    return None


def validate_feed(url: str, client: httpx.Client) -> bool:
    resp = get(url, client=client)
    if resp is None or resp.status_code != 200:
        return False
    parsed = feedparser.parse(resp.content)
    if parsed.bozo and not parsed.entries:
        return False
    if len(parsed.entries) <= MIN_ENTRIES:
        return False
    first = parsed.entries[0]
    newest_struct = getattr(first, "published_parsed", None) or getattr(first, "updated_parsed", None)
    if not newest_struct:
        return False
    newest = datetime(*newest_struct[:6], tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - newest > MAX_NEWEST_ITEM_AGE:
        return False
    return True


def discover_for_outlet(outlet: dict, client: httpx.Client) -> str | None:
    homepage = outlet["homepage"]
    resp = get(homepage, client=client)
    if resp is not None and resp.status_code == 200:
        candidate = find_link_tag_feed(resp.text, homepage)
        if candidate and validate_feed(candidate, client):
            return candidate

    for path in FALLBACK_PATHS:
        candidate = urljoin(homepage, path)
        if validate_feed(candidate, client):
            return candidate

    return None


def main() -> int:
    yaml = YAML()
    yaml.preserve_quotes = True
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        config = yaml.load(f)

    ok = True
    with httpx.Client(follow_redirects=True, timeout=15.0) as client:
        for outlet in config["outlets"]:
            if not outlet.get("enabled", True):
                continue
            name = outlet["name"]
            print(f"Discovering feed for {name} ...", file=sys.stderr)
            feed_url = discover_for_outlet(outlet, client)
            if feed_url:
                print(f"  -> {feed_url}")
                outlet["rss_url"] = feed_url
            else:
                print(f"  -> NOT FOUND. {name} needs a fallback (section-page scraping) or a manual look.")
                ok = False

    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.dump(config, f)
    print(f"\nWrote results to {CONFIG_PATH}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
