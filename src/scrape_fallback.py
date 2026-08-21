"""Phase 1 fallback ingestion path for outlets with no usable RSS feed.

Per BUILD_PLAN.md: "If an outlet has no usable feed, fall back to parsing
its section landing pages for article links. Keep this behind the same
interface so the rest of the pipeline does not care."

Both The Daily Star and The Business Standard append a trailing numeric
node/story ID to every real article URL (category and utility pages don't
have one) — that is the one heuristic that held up checking real homepage
HTML from both outlets, so it's what this module filters on. It will not
catch every last article (TBS in particular has some slug-only URLs), but
it produces zero false positives on the outlets checked, which matters more
than recall for a coverage-counting scorer.

published_at is deliberately left None here: the homepage gives no reliable
publish timestamp. src/extract.py (Phase 3) is expected to backfill it from
each article's own metadata during body extraction.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

ARTICLE_ID_RE = re.compile(r"-\d{5,}(?:[/?#]|$)")

EXCLUDE_PATH_PREFIXES = (
    "/job/", "/jobs/", "/archive", "/author/", "/tag/", "/tags/",
    "/video/", "/videos/", "/photo/", "/photos/", "/gallery/",
    "/epaper", "/e-paper", "/classifieds", "/register", "/login",
    "/search",
    # tbsnews.net runs a Bangla-language section under the same domain.
    # BUILD_PLAN.md scopes this project to "five Bangladeshi English
    # dailies" — out of scope for v1, found via a Phase 4 cluster audit.
    "/bangla/",
)

# Substring (not just prefix) checks: some outlets embed the junk marker
# inside the slug itself, e.g. thedailystar.net/todays-gallery-20260817-...
# which still ends in a numeric ID and would otherwise pass as an article.
EXCLUDE_PATH_SUBSTRINGS = ("gallery", "/video", "/photo")

MIN_LINK_TEXT_LEN = 15


def extract_article_links(html: str, homepage_url: str) -> list[tuple[str, str]]:
    """Return [(absolute_url, link_text), ...] for likely article links on a
    homepage or section page, in document order, deduplicated."""
    soup = BeautifulSoup(html, "lxml")
    home_netloc = urlsplit(homepage_url).netloc

    seen: set[str] = set()
    results: list[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True)
        if len(text) < MIN_LINK_TEXT_LEN:
            continue

        full_url = urljoin(homepage_url, a["href"])
        parts = urlsplit(full_url)
        if parts.netloc != home_netloc:
            continue
        path_lower = parts.path.lower()
        if any(parts.path.startswith(p) for p in EXCLUDE_PATH_PREFIXES):
            continue
        if any(s in path_lower for s in EXCLUDE_PATH_SUBSTRINGS):
            continue
        if not ARTICLE_ID_RE.search(parts.path):
            continue

        clean_url = f"{parts.scheme}://{parts.netloc}{parts.path}"
        if clean_url in seen:
            continue
        seen.add(clean_url)
        results.append((clean_url, text))

    return results
