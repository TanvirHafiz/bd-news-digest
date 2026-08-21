"""Shared polite-fetch HTTP client: rate limiting + robots.txt, used by
discover_feeds.py and fetch.py so the crawling rules live in exactly one
place.
"""

from __future__ import annotations

import time
import urllib.robotparser
from urllib.parse import urlsplit

import httpx

USER_AGENT = "bd-digest/1.0 (+https://example.invalid/bd-digest; contact@example.invalid)"
MIN_INTERVAL_SECONDS = 2.0
TIMEOUT = httpx.Timeout(15.0)

_last_request_at: dict[str, float] = {}
_robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}


def _domain(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _robots_for(domain: str, scheme: str) -> urllib.robotparser.RobotFileParser:
    if domain not in _robots_cache:
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(f"{scheme}://{domain}/robots.txt")
        # Not rp.read(): it fetches with urllib's default "Python-urllib/x.y"
        # UA, which several of these outlets 403 on — and RobotFileParser
        # treats a 401/403 as "disallow everything". Fetch with our real UA
        # instead and hand the text to parse().
        try:
            resp = httpx.get(
                f"{scheme}://{domain}/robots.txt",
                headers={"User-Agent": USER_AGENT},
                timeout=TIMEOUT,
                follow_redirects=True,
            )
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
            elif resp.status_code in (401, 403):
                rp.disallow_all = True
            else:
                rp.allow_all = True
        except httpx.HTTPError:
            # Unreachable robots.txt: fail open, most outlets don't publish one.
            rp.allow_all = True
        _robots_cache[domain] = rp
    return _robots_cache[domain]


def allowed(url: str) -> bool:
    parts = urlsplit(url)
    domain = parts.netloc.lower()
    rp = _robots_for(domain, parts.scheme or "https")
    try:
        return rp.can_fetch(USER_AGENT, url)
    except Exception:
        return True


def _throttle(domain: str) -> None:
    last = _last_request_at.get(domain)
    if last is not None:
        wait = MIN_INTERVAL_SECONDS - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
    _last_request_at[domain] = time.monotonic()


def get(url: str, client: httpx.Client | None = None) -> httpx.Response | None:
    """Politely GET a URL: checks robots.txt, enforces a per-domain rate
    limit, returns None (rather than raising) on any request failure so
    callers can log-and-continue across a batch of outlets/feeds."""
    if not allowed(url):
        return None
    domain = _domain(url)
    _throttle(domain)
    owns_client = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=TIMEOUT)
    try:
        resp = client.get(url, headers={"User-Agent": USER_AGENT})
        return resp
    except httpx.HTTPError:
        return None
    finally:
        if owns_client:
            client.close()
