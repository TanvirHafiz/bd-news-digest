"""Phase 4 clustering: group extracted articles covering the same story.

1. Embed title + first 400 words of body via bge-m3 (Ollama /api/embed).
2. Within a rolling window, union-find articles whose cosine similarity
   clears SIMILARITY_THRESHOLD.
3. A cluster where every member is from the same outlet isn't a coverage
   signal (no independent corroboration) — demoted back to singletons
   rather than merged.
4. event_derived: 3+ members sharing a verbatim 10+-word quote are almost
   certainly transcribing the same press event, not independently
   verifying it; score.py is expected to discount these.

Full rebuild each run: clusters/cluster_members for the current Asia/Dhaka
day are cleared and rebuilt from scratch. Simpler than incremental
re-clustering and fine at this data volume; revisit if/when Phase 9
automation needs it to be cheaper.
"""

from __future__ import annotations

import argparse
import re
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np

from src import db

OLLAMA_URL = "http://localhost:11434/api/embed"
EMBED_MODEL = "bge-m3"
EMBED_BATCH_SIZE = 32

WINDOW_HOURS = 36
SIMILARITY_THRESHOLD = 0.80
NEAR_DUPLICATE_SIMILARITY = 0.92
NEAR_DUPLICATE_SPAN_WORDS = 15
EVENT_QUOTE_MIN_WORDS = 10
EVENT_QUOTE_MIN_MEMBERS = 3

DHAKA_OFFSET = timedelta(hours=6)


def _embed_text(article) -> str:
    words = (article["body_text"] or "").split()
    return f"{article['title']} {' '.join(words[:400])}".strip()


def embed_pending(conn) -> int:
    """Compute + store embeddings for extracted articles that don't have
    one yet. Returns count embedded."""
    rows = conn.execute(
        """SELECT a.id, a.title, a.body_text FROM articles a
           LEFT JOIN embeddings e ON e.article_id = a.id
           WHERE a.status = 'extracted' AND e.article_id IS NULL"""
    ).fetchall()
    if not rows:
        return 0

    count = 0
    with httpx.Client(timeout=60.0) as client:
        for i in range(0, len(rows), EMBED_BATCH_SIZE):
            batch = rows[i : i + EMBED_BATCH_SIZE]
            texts = [_embed_text(r) for r in batch]
            resp = client.post(OLLAMA_URL, json={"model": EMBED_MODEL, "input": texts})
            resp.raise_for_status()
            vectors = resp.json()["embeddings"]
            for row, vec in zip(batch, vectors):
                arr = np.asarray(vec, dtype=np.float32)
                conn.execute(
                    "INSERT OR REPLACE INTO embeddings (article_id, vector, model) VALUES (?, ?, ?)",
                    (row["id"], arr.tobytes(), EMBED_MODEL),
                )
                count += 1
    return count


def load_window(conn, hours: int = WINDOW_HOURS):
    """Extracted articles with embeddings, published within the last
    `hours` of real time (a live pipeline's 'now')."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = conn.execute(
        """SELECT a.id, a.outlet, a.title, a.url, a.published_at, a.feed_position,
                  a.body_text, e.vector
           FROM articles a
           JOIN embeddings e ON e.article_id = a.id
           WHERE a.status = 'extracted' AND a.published_at >= ?
           ORDER BY a.published_at DESC""",
        (cutoff,),
    ).fetchall()
    articles = []
    vectors = []
    for r in rows:
        articles.append(r)
        vectors.append(np.frombuffer(r["vector"], dtype=np.float32))
    return articles, (np.vstack(vectors) if vectors else np.empty((0, 0)))


class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def build_clusters(articles, vectors) -> list[list[int]]:
    """Returns groups as lists of indices into `articles`, after splitting
    any group that turned out to be single-outlet back into singletons."""
    n = len(articles)
    if n == 0:
        return []

    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1e-8
    unit = vectors / norms
    sim = unit @ unit.T

    uf = UnionFind(n)
    for i in range(n):
        for j in range(i + 1, n):
            if sim[i, j] >= SIMILARITY_THRESHOLD:
                uf.union(i, j)

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(uf.find(i), []).append(i)

    final_groups: list[list[int]] = []
    for members in groups.values():
        outlets = {articles[i]["outlet"] for i in members}
        if len(members) > 1 and len(outlets) == 1:
            # Same-outlet-only merge isn't a coverage signal: demote to
            # singletons rather than pretend it's cross-outlet confirmation.
            final_groups.extend([m] for m in members)
        else:
            final_groups.append(members)

    return final_groups


_WORD_RE = re.compile(r"\S+")


def _normalized_words(text: str) -> list[str]:
    return [w.lower().strip('.,;:!?"’‘“”()') for w in _WORD_RE.findall(text or "")]


def share_verbatim_span(text_a: str, text_b: str, min_words: int) -> bool:
    """True if the two texts share a contiguous run of >= min_words
    identical (normalized) words — a crude but effective lifted-text
    detector."""
    words_a = _normalized_words(text_a)
    words_b = _normalized_words(text_b)
    if len(words_a) < min_words or len(words_b) < min_words:
        return False

    b_ngrams = {tuple(words_b[i : i + min_words]) for i in range(len(words_b) - min_words + 1)}
    for i in range(len(words_a) - min_words + 1):
        if tuple(words_a[i : i + min_words]) in b_ngrams:
            return True
    return False


_QUOTE_RE = re.compile(r'["“]([^"“”]{20,})["”]')


def _long_quotes(text: str, min_words: int) -> list[str]:
    return [q for q in _QUOTE_RE.findall(text or "") if len(q.split()) >= min_words]


def detect_event_derived(member_texts: list[str]) -> bool:
    """3+ members sharing a verbatim 10+-word quoted span => almost
    certainly the same press-conference/statement transcribed independently,
    not independently verified reporting. Doesn't attempt real speaker
    attribution — near-verbatim identical long quotes across 3+ outlets is
    already strong enough evidence on its own."""
    all_quotes = [q for text in member_texts for q in _long_quotes(text, EVENT_QUOTE_MIN_WORDS)]
    if len(all_quotes) < EVENT_QUOTE_MIN_MEMBERS:
        return False

    for i, quote in enumerate(all_quotes):
        hits = sum(1 for text in member_texts if share_verbatim_span(quote, text, EVENT_QUOTE_MIN_WORDS))
        if hits >= EVENT_QUOTE_MIN_MEMBERS:
            return True
    return False


def current_dhaka_day() -> str:
    return (datetime.now(timezone.utc) + DHAKA_OFFSET).strftime("%Y-%m-%d")


def persist_clusters(conn, articles, groups: list[list[int]], day: str) -> dict[str, int]:
    # summaries.cluster_id is a foreign key into clusters(id) with no
    # cascade, so it has to be cleared before clusters/cluster_members on
    # a rebuild — otherwise a second same-day run (which is exactly what a
    # twice-daily schedule does) hits an orphaned-reference FK violation on
    # the DELETE FROM clusters below. Found via a same-day pipeline re-run.
    conn.execute(
        "DELETE FROM summaries WHERE cluster_id IN (SELECT id FROM clusters WHERE day = ?)",
        (day,),
    )
    conn.execute(
        "DELETE FROM cluster_members WHERE cluster_id IN (SELECT id FROM clusters WHERE day = ?)",
        (day,),
    )
    conn.execute("DELETE FROM clusters WHERE day = ?", (day,))

    now_iso = datetime.now(timezone.utc).isoformat()
    counts = {"clusters": 0, "multi_outlet": 0, "singletons": 0, "event_derived": 0}

    for members in groups:
        member_articles = [articles[i] for i in members]
        # Lead title: the most prominent member (lowest feed_position),
        # falling back to the most recently published.
        lead = min(
            member_articles,
            key=lambda a: (a["feed_position"] if a["feed_position"] is not None else 10**9),
        )
        outlets = {a["outlet"] for a in member_articles}
        event_derived = len(members) >= EVENT_QUOTE_MIN_MEMBERS and detect_event_derived(
            [a["body_text"] for a in member_articles]
        )

        cur = conn.execute(
            "INSERT INTO clusters (day, lead_title, score, lane, event_derived, created_at) VALUES (?, ?, NULL, NULL, ?, ?)",
            (day, lead["title"], 1 if event_derived else 0, now_iso),
        )
        cluster_id = cur.lastrowid
        for a in member_articles:
            conn.execute(
                "INSERT INTO cluster_members (cluster_id, article_id) VALUES (?, ?)",
                (cluster_id, a["id"]),
            )

        counts["clusters"] += 1
        if len(outlets) > 1:
            counts["multi_outlet"] += 1
        else:
            counts["singletons"] += 1
        if event_derived:
            counts["event_derived"] += 1

    return counts


def run() -> dict[str, int]:
    with db.get_conn() as conn:
        n_embedded = embed_pending(conn)
        articles, vectors = load_window(conn)
        groups = build_clusters(articles, vectors)
        day = current_dhaka_day()
        counts = persist_clusters(conn, articles, groups, day)
        counts["embedded_this_run"] = n_embedded
        counts["window_articles"] = len(articles)
        return counts


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.cluster")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Embed pending articles and rebuild today's clusters.")
    report = sub.add_parser("report", help="Print today's clusters for eyeballing.")
    report.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    if args.command == "run":
        counts = run()
        for k, v in counts.items():
            print(f"{k:<20} {v}")
    elif args.command == "report":
        day = current_dhaka_day()
        with db.get_conn() as conn:
            clusters = conn.execute(
                "SELECT id, lead_title, event_derived FROM clusters WHERE day = ? ORDER BY id DESC LIMIT ?",
                (day, args.limit),
            ).fetchall()
            for c in clusters:
                members = conn.execute(
                    """SELECT a.outlet, a.title FROM cluster_members cm
                       JOIN articles a ON a.id = cm.article_id
                       WHERE cm.cluster_id = ?""",
                    (c["id"],),
                ).fetchall()
                flag = " [EVENT-DERIVED]" if c["event_derived"] else ""
                print(f"\n=== cluster {c['id']}{flag}: {c['lead_title']}")
                for m in members:
                    print(f"    - {m['outlet']}: {m['title']}")


if __name__ == "__main__":
    raise SystemExit(_cli())
