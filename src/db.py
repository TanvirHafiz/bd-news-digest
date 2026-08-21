"""SQLite schema and access helpers for bd-digest.

Run `python -m src.db init` to create the database. Safe to re-run: all DDL
uses IF NOT EXISTS, and CREATE INDEX statements are guarded the same way.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "digest.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
  id            INTEGER PRIMARY KEY,
  url           TEXT UNIQUE NOT NULL,
  url_hash      TEXT UNIQUE NOT NULL,
  outlet        TEXT NOT NULL,
  title         TEXT NOT NULL,
  byline_raw    TEXT,
  byline_class  TEXT,        -- staff | named | desk | wire | unknown
  section       TEXT,
  published_at  TEXT,        -- ISO8601 UTC
  first_seen    TEXT NOT NULL,
  feed_position INTEGER,     -- prominence proxy
  body_text     TEXT,
  word_count    INTEGER,
  status        TEXT,        -- new | filtered_out | extracted | failed
  reject_reason TEXT
);

CREATE TABLE IF NOT EXISTS embeddings (
  article_id INTEGER PRIMARY KEY REFERENCES articles(id),
  vector     BLOB NOT NULL,  -- float32 numpy bytes
  model      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clusters (
  id           INTEGER PRIMARY KEY,
  day          TEXT NOT NULL,           -- YYYY-MM-DD (Asia/Dhaka)
  lead_title   TEXT,
  score        REAL,
  lane         TEXT,                    -- confirmed | exclusive | brief
  event_derived INTEGER DEFAULT 0,
  created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cluster_members (
  cluster_id INTEGER REFERENCES clusters(id),
  article_id INTEGER REFERENCES articles(id),
  PRIMARY KEY (cluster_id, article_id)
);

CREATE TABLE IF NOT EXISTS summaries (
  cluster_id  INTEGER PRIMARY KEY REFERENCES clusters(id),
  headline    TEXT NOT NULL,
  body        TEXT NOT NULL,
  facts_json  TEXT,          -- extracted facts with source attribution
  model       TEXT,
  verified    INTEGER,       -- number check passed
  created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_articles_day ON articles(published_at);
CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
"""

# Tracking-param prefixes stripped during URL canonicalization, so the same
# article shared with different campaign tags still dedupes to one url_hash.
_STRIP_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "ref", "ref_src", "amp")


def canonicalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    kept = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not any(k.lower().startswith(p) for p in _STRIP_QUERY_PREFIXES)
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(kept), ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(canonicalize_url(url).encode("utf-8")).hexdigest()


def connect(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def get_conn(db_path: Path | str = DB_PATH):
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(db_path: Path | str = DB_PATH) -> None:
    with get_conn(db_path) as conn:
        conn.executescript(SCHEMA)


def insert_article(conn: sqlite3.Connection, **fields) -> int | None:
    """Insert a new article. Returns the row id, or None if it already existed
    (url_hash conflict => ignore, per BUILD_PLAN.md so re-polling is free)."""
    url = fields["url"]
    columns = [
        "url", "url_hash", "outlet", "title", "byline_raw", "byline_class",
        "section", "published_at", "first_seen", "feed_position",
        "body_text", "word_count", "status", "reject_reason",
    ]
    row = {c: fields.get(c) for c in columns}
    row["url"] = url
    row["url_hash"] = url_hash(url)
    placeholders = ", ".join(f":{c}" for c in columns)
    cur = conn.execute(
        f"INSERT OR IGNORE INTO articles ({', '.join(columns)}) VALUES ({placeholders})",
        row,
    )
    return cur.lastrowid if cur.rowcount else None


def article_exists(conn: sqlite3.Connection, url: str) -> bool:
    cur = conn.execute("SELECT 1 FROM articles WHERE url_hash = ?", (url_hash(url),))
    return cur.fetchone() is not None


def counts_by_outlet(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT outlet, COUNT(*) AS n FROM articles GROUP BY outlet ORDER BY n DESC"
    ).fetchall()


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.db")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create the database and schema (idempotent).")
    stats = sub.add_parser("stats", help="Print article counts per outlet.")
    args = parser.parse_args()

    if args.command == "init":
        init_db()
        print(f"Initialized database at {DB_PATH}")
    elif args.command == "stats":
        with get_conn() as conn:
            for row in counts_by_outlet(conn):
                print(f"{row['outlet']:<28} {row['n']}")


if __name__ == "__main__":
    _cli()
