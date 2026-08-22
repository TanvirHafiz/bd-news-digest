"""Phase 6 summarization: two-call pattern per cluster (fact extraction,
then prose from facts only), guarded against hallucination.

Lane-dependent corroboration rule: BUILD_PLAN.md's "write ... using only
facts appearing in two or more sources" is written with 'confirmed'
clusters (3+ ownership groups) in mind. Applied literally to 'exclusive'
clusters (1-2 groups, by definition never able to reach 2+ *independent*
sources corroborating each other) it would produce an empty summary every
time, which contradicts Phase 7's own template showing exclusive items
with full prose. So: confirmed clusters keep the strict 2+-source filter;
exclusive clusters summarize the single/dual outlet's own reported facts
directly, with no corroboration requirement (there is nothing else to
corroborate against). Both lanes go through the same hallucination guard.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

from src import db
from src.cluster import current_dhaka_day

OLLAMA_GENERATE_URL = "http://localhost:11434/api/generate"
MODEL_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "model.yaml"

OLLAMA_OPTIONS = {
    "num_ctx": 16384,
    "temperature": 0.2,
    "top_p": 0.9,
    "repeat_penalty": 1.05,
}
KEEP_ALIVE = "30m"
GENERATE_TIMEOUT = 300.0

MIN_CORROBORATION_SOURCES = 2


def load_default_model() -> str:
    with open(MODEL_CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)["model"]


def ollama_generate(prompt: str, model: str, json_format: bool = False, client: httpx.Client | None = None) -> dict:
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "keep_alive": KEEP_ALIVE,
        "options": OLLAMA_OPTIONS,
    }
    if json_format:
        payload["format"] = "json"

    owns_client = client is None
    client = client or httpx.Client(timeout=GENERATE_TIMEOUT)
    try:
        resp = client.post(OLLAMA_GENERATE_URL, json=payload)
        resp.raise_for_status()
        data = resp.json()
        return {
            "text": data.get("response", ""),
            "eval_count": data.get("eval_count", 0),
            "eval_duration_ns": data.get("eval_duration", 0),
        }
    finally:
        if owns_client:
            client.close()


# --- Call 1: fact extraction ---

FACTS_SYSTEM_INSTRUCTION = """You are a neutral fact-extraction tool for a Bangladesh news aggregator. Below are articles from different outlets about the same news story. Extract only facts explicitly stated in the text below — never infer or add anything. For each distinct factual claim, list every outlet that reported it and any numbers/figures involved. A claim reported by only one outlet goes in "single_sourced" instead of "facts".

Respond with JSON only, in exactly this shape:
{"facts": [{"claim": "...", "sources": ["Outlet A", "Outlet B"], "numbers": ["..."]}], "single_sourced": [{"claim": "...", "source": "Outlet A"}]}

ARTICLES:
"""


def build_facts_prompt(members: list) -> str:
    parts = [FACTS_SYSTEM_INSTRUCTION]
    for m in members:
        parts.append(f"\n--- Outlet: {m['outlet']} ---\n{m['body_text']}\n")
    return "".join(parts)


def extract_facts(members: list, model: str, client: httpx.Client) -> dict | None:
    prompt = build_facts_prompt(members)
    result = ollama_generate(prompt, model, json_format=True, client=client)
    try:
        parsed = json.loads(result["text"])
    except json.JSONDecodeError:
        return None
    if "facts" not in parsed:
        return None
    parsed.setdefault("single_sourced", [])
    parsed["_eval_count"] = result["eval_count"]
    parsed["_eval_duration_ns"] = result["eval_duration_ns"]
    return parsed


# --- Call 2: prose ---

def build_prose_prompt(facts: list, corroboration_required: bool, exclude_terms: list[str] | None = None) -> str:
    fact_lines = "\n".join(f"- {f['claim']} [sources: {', '.join(f['sources'])}]" for f in facts)
    scope_note = (
        "These facts are all corroborated by 2 or more independent outlets."
        if corroboration_required
        else "These facts come from the outlet(s) covering this story."
    )
    exclude_note = ""
    if exclude_terms:
        exclude_note = (
            "\n\nThe following details could NOT be verified against the source facts on a prior attempt "
            f"and must be removed or corrected: {', '.join(exclude_terms)}."
        )

    return f"""You are writing a short, neutral news digest entry. {scope_note} Do not add any information not present in the facts below. Plain declarative news style. No editorializing, no adjectives implying judgement.

Output in exactly this format (two lines, nothing else):
HEADLINE: <one line, no more than 12 words, sentence case — capitalize only the first word and proper nouns, NOT every word>
BODY: <three to four plain declarative sentences>

FACTS:
{fact_lines}{exclude_note}
"""


_HEADLINE_RE = re.compile(r"^HEADLINE:\s*(.+)$", re.MULTILINE)
_BODY_RE = re.compile(r"^BODY:\s*(.+)$", re.MULTILINE | re.DOTALL)


def parse_prose_response(text: str) -> tuple[str, str] | None:
    h_match = _HEADLINE_RE.search(text)
    b_match = _BODY_RE.search(text)
    if not h_match or not b_match:
        return None
    headline = h_match.group(1).strip()
    body = b_match.group(1).strip()
    return headline, body


def generate_prose(
    facts: list, model: str, client: httpx.Client, corroboration_required: bool, exclude_terms: list[str] | None = None
) -> tuple[str, str, int] | None:
    """Returns (headline, body, eval_count) or None if unparseable."""
    prompt = build_prose_prompt(facts, corroboration_required, exclude_terms)
    result = ollama_generate(prompt, model, json_format=False, client=client)
    parsed = parse_prose_response(result["text"])
    if parsed is None:
        return None
    return parsed[0], parsed[1], result["eval_count"]


# --- Hallucination guard ---

_NUMBER_RE = re.compile(r"\b\d[\d,]*\.?\d*\b")
_CURRENCY_RE = re.compile(r"(?:৳|Tk\.?|Taka)\s?[\d,]+(?:\.\d+)?(?:\s*(?:crore|lakh|cr|thousand|million|billion))?", re.IGNORECASE)
_PERCENT_RE = re.compile(r"\b\d+(?:\.\d+)?\s?%")
# Multi-word capitalized runs: a much lower false-positive rate than
# single capitalized words (which trigger on ordinary sentence-initial
# capitalization). Catches names, places, and organizations well enough
# for a verification pass; it doesn't need to be exhaustive NLP, it needs
# to catch invented specifics.
#
# No "." inside a word: an earlier version allowed it (for abbreviations
# like "U.S.") but that let a match bleed across a sentence boundary —
# "...on 19 August. The Appellate Division..." parsed as one run,
# "August. The Appellate Division", which can never appear verbatim
# anywhere. Found via a real Ollama output during Phase 6 testing.
_PROPER_NOUN_RE = re.compile(r"\b[A-Z][a-zA-Z']+(?:\s+[A-Z][a-zA-Z']+){1,4}\b")

# A match starting with one of these is almost always a proper noun phrase
# preceded by an ordinary sentence-initial article/pronoun, not part of the
# name itself — "The Appellate Division" fails verification even though
# "Appellate Division" (lowercase "the" mid-sentence in the source) is
# exactly what's in the text. Stripped from the front of a match rather
# than excluded outright, since the remainder is still worth checking.
_LEADING_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "he", "she", "it",
    "they", "we", "you", "in", "on", "at", "by", "for", "with", "of", "and",
    "but", "or", "since", "after", "before", "during", "according", "as",
    "if", "when", "while", "because", "although",
}


def _strip_leading_stopwords(phrase: str) -> str | None:
    words = phrase.split()
    while len(words) > 2 and words[0].lower() in _LEADING_STOPWORDS:
        words = words[1:]
    if len(words) >= 2 and words[0].lower() not in _LEADING_STOPWORDS:
        return " ".join(words)
    if len(words) == 2 and words[0].lower() in _LEADING_STOPWORDS:
        return None  # nothing left worth checking (e.g. "The Committee" -> just "Committee")
    return " ".join(words) if len(words) >= 2 else None


def extract_checkable_tokens(text: str) -> set[str]:
    tokens = set()
    tokens.update(_CURRENCY_RE.findall(text))
    tokens.update(_PERCENT_RE.findall(text))
    for raw in _PROPER_NOUN_RE.findall(text):
        stripped = _strip_leading_stopwords(raw)
        if stripped:
            tokens.add(stripped)
    # Bare numbers only when not already part of a currency/percent match
    # (avoids double-flagging "500" inside "Tk 500").
    non_currency_text = _CURRENCY_RE.sub(" ", text)
    non_currency_text = _PERCENT_RE.sub(" ", non_currency_text)
    tokens.update(m for m in _NUMBER_RE.findall(non_currency_text) if len(m) >= 3)
    return {t.strip() for t in tokens if t.strip()}


def verify_tokens(tokens: set[str], source_texts: list[str]) -> list[str]:
    combined = " ".join(source_texts)
    combined_norm = re.sub(r"\s+", " ", combined).lower()
    failing = []
    for token in tokens:
        token_norm = re.sub(r"\s+", " ", token).lower()
        if token_norm not in combined_norm:
            failing.append(token)
    return failing


# --- Orchestration ---

def summarize_cluster(cluster_id: int, members: list, lane: str, model: str, client: httpx.Client) -> dict:
    """Returns {status, headline, body, model, verified, facts_json,
    eval_count, elapsed_s} — the last two for the Phase 6 model bake-off."""
    t0 = time.monotonic()
    total_eval_count = 0

    facts_result = extract_facts(members, model, client)
    if facts_result is None:
        return {"status": "failed", "headline": None, "body": None, "eval_count": 0, "elapsed_s": time.monotonic() - t0}
    total_eval_count += facts_result.get("_eval_count", 0)

    corroboration_required = lane == "confirmed"
    if corroboration_required:
        usable_facts = [f for f in facts_result["facts"] if len(f.get("sources", [])) >= MIN_CORROBORATION_SOURCES]
    else:
        # A 1-2 outlet exclusive cluster will often have everything land in
        # "single_sourced" — the extraction prompt's own multi-outlet
        # framing means a claim from the only outlet in the cluster can
        # never be "reported by 2+ outlets". Use every claim regardless of
        # which bucket it landed in; there's nothing else to corroborate
        # against in an exclusive cluster by definition.
        usable_facts = list(facts_result["facts"]) + [
            {"claim": f["claim"], "sources": [f["source"]], "numbers": []}
            for f in facts_result.get("single_sourced", [])
        ]

    if not usable_facts:
        return {
            "status": "no_corroborated_facts", "headline": None, "body": None,
            "facts_json": json.dumps(facts_result), "eval_count": total_eval_count,
            "elapsed_s": time.monotonic() - t0,
        }

    source_texts = [m["body_text"] for m in members]

    exclude_terms = None
    for attempt in range(2):
        parsed = generate_prose(usable_facts, model, client, corroboration_required, exclude_terms)
        if parsed is None:
            continue
        headline, body, eval_count = parsed
        total_eval_count += eval_count
        # Extracted separately, not concatenated: joining them with a
        # single space lets the proper-noun regex chain the last
        # capitalized word of the headline straight into the first
        # capitalized word of the body's next sentence (e.g. "...Dhaka
        # University" + "At least six..." reads as one fake three-word
        # name, "Dhaka University At"). Found via a real headline-only
        # drop that had nothing wrong with it.
        tokens = extract_checkable_tokens(headline) | extract_checkable_tokens(body)
        failing = verify_tokens(tokens, source_texts)
        if not failing:
            return {
                "status": "ok" if attempt == 0 else "regenerated",
                "headline": headline,
                "body": body,
                "verified": 1,
                "facts_json": json.dumps(facts_result),
                "eval_count": total_eval_count,
                "elapsed_s": time.monotonic() - t0,
            }
        exclude_terms = failing  # feeds into the next attempt's prompt

    # Both attempts failed verification: drop to headline-only. body is ""
    # rather than None — summaries.body is NOT NULL in the schema, and an
    # empty string is the correct representation of "no verified body
    # text" anyway (found via a same-day pipeline re-run: None crashed the
    # INSERT with a NOT NULL violation and silently aborted the rest of
    # that day's summarization loop).
    fallback_headline = usable_facts[0]["claim"] if usable_facts else None
    return {
        "status": "headline_only",
        "headline": fallback_headline,
        "body": "",
        "verified": 0,
        "facts_json": json.dumps(facts_result),
        "eval_count": total_eval_count,
        "elapsed_s": time.monotonic() - t0,
    }


BAKEOFF_OUTPUT_PATH = Path(__file__).resolve().parent.parent / "output" / "bakeoff_results.md"


def pick_bakeoff_clusters(conn, limit: int) -> list:
    day = current_dhaka_day()
    return conn.execute(
        """SELECT id, lane, score FROM clusters
           WHERE day = ? AND lane IN ('confirmed', 'exclusive')
           ORDER BY score DESC LIMIT ?""",
        (day, limit),
    ).fetchall()


def run_bakeoff(models: list[str], limit: int = 10) -> None:
    with db.get_conn() as conn:
        clusters = pick_bakeoff_clusters(conn, limit)
        if not clusters:
            print("No confirmed/exclusive clusters available for bake-off.", file=sys.stderr)
            return

        cluster_members = {}
        for c in clusters:
            cluster_members[c["id"]] = conn.execute(
                """SELECT a.outlet, a.body_text FROM cluster_members cm JOIN articles a ON a.id = cm.article_id
                   WHERE cm.cluster_id = ?""",
                (c["id"],),
            ).fetchall()

    lines = [f"# Model bake-off — {datetime.now(timezone.utc).isoformat()}", ""]
    lines.append(f"{len(clusters)} clusters, models: {', '.join(models)}")

    summary_stats = {m: {"n": 0, "verified_first_try": 0, "headline_only": 0, "total_eval": 0, "total_s": 0.0} for m in models}

    with httpx.Client(timeout=GENERATE_TIMEOUT) as client:
        for c in clusters:
            members = cluster_members[c["id"]]
            lines.append(f"\n## Cluster {c['id']} [{c['lane']}] score={c['score']:.3f}")
            for model in models:
                result = summarize_cluster(c["id"], members, c["lane"], model, client)
                stats = summary_stats[model]
                stats["n"] += 1
                stats["total_eval"] += result.get("eval_count", 0)
                stats["total_s"] += result.get("elapsed_s", 0.0)
                if result["status"] == "ok":
                    stats["verified_first_try"] += 1
                if result["status"] == "headline_only":
                    stats["headline_only"] += 1

                tok_s = result.get("eval_count", 0) / result["elapsed_s"] if result.get("elapsed_s") else 0
                lines.append(f"\n**{model}** — status={result['status']}, {tok_s:.1f} tok/s, {result['elapsed_s']:.1f}s")
                lines.append(f"- HEADLINE: {result['headline']}")
                if result.get("body"):
                    lines.append(f"- BODY: {result['body']}")

    lines.append("\n\n## Aggregate stats\n")
    lines.append("| model | n | verified first try | headline_only (guard failures) | avg tok/s |")
    lines.append("|---|---|---|---|---|")
    for model, stats in summary_stats.items():
        avg_tok_s = stats["total_eval"] / stats["total_s"] if stats["total_s"] else 0
        lines.append(
            f"| {model} | {stats['n']} | {stats['verified_first_try']}/{stats['n']} | "
            f"{stats['headline_only']}/{stats['n']} | {avg_tok_s:.1f} |"
        )

    BAKEOFF_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    BAKEOFF_OUTPUT_PATH.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {BAKEOFF_OUTPUT_PATH}")
    for model, stats in summary_stats.items():
        avg_tok_s = stats["total_eval"] / stats["total_s"] if stats["total_s"] else 0
        print(f"{model}: {stats['verified_first_try']}/{stats['n']} verified first try, {avg_tok_s:.1f} tok/s")


def run(model: str | None = None, lanes: tuple[str, ...] = ("confirmed", "exclusive")) -> dict[str, int]:
    model = model or load_default_model()
    day = current_dhaka_day()
    counts = {"ok": 0, "regenerated": 0, "headline_only": 0, "no_corroborated_facts": 0, "failed": 0}

    with db.get_conn() as conn, httpx.Client(timeout=GENERATE_TIMEOUT) as client:
        placeholders = ",".join("?" * len(lanes))
        clusters = conn.execute(
            f"SELECT id, lane FROM clusters WHERE day = ? AND lane IN ({placeholders})",
            (day, *lanes),
        ).fetchall()

        for c in clusters:
            members = conn.execute(
                """SELECT a.outlet, a.body_text FROM cluster_members cm JOIN articles a ON a.id = cm.article_id
                   WHERE cm.cluster_id = ?""",
                (c["id"],),
            ).fetchall()
            if not members:
                continue

            try:
                result = summarize_cluster(c["id"], members, c["lane"], model, client)
            except httpx.HTTPError as e:
                # One cluster's transient network/timeout failure (e.g. a
                # slow generation call under GPU load) must not silently
                # cost every other cluster that day their summary too —
                # found via a same-day pipeline re-run where a single
                # timeout aborted all remaining clusters in the loop.
                print(f"WARNING: cluster {c['id']} summarization request failed: {e}", file=sys.stderr)
                counts["failed"] = counts.get("failed", 0) + 1
                continue

            counts[result["status"]] = counts.get(result["status"], 0) + 1

            if result["headline"] is not None:
                conn.execute(
                    """INSERT OR REPLACE INTO summaries (cluster_id, headline, body, facts_json, model, verified, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        c["id"], result["headline"], result.get("body") or "", result.get("facts_json"),
                        model, result.get("verified", 0), datetime.now(timezone.utc).isoformat(),
                    ),
                )
                if result["status"] in ("headline_only", "no_corroborated_facts"):
                    print(f"WARNING: cluster {c['id']} -> {result['status']}", file=sys.stderr)
            conn.commit()

    return counts


def _cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m src.summarize")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="Summarize today's confirmed+exclusive clusters.")
    run_p.add_argument("--model", default=None)
    report = sub.add_parser("report", help="Print today's summaries.")
    bakeoff = sub.add_parser("bakeoff", help="Run multiple models over the same clusters and compare.")
    bakeoff.add_argument("--models", nargs="+", default=["mistral-small3.2:24b", "gemma3:27b"])
    bakeoff.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()

    if args.command == "run":
        counts = run(model=args.model)
        for k, v in counts.items():
            print(f"{k:<22} {v}")
    elif args.command == "bakeoff":
        run_bakeoff(args.models, limit=args.limit)
    elif args.command == "report":
        day = current_dhaka_day()
        with db.get_conn() as conn:
            rows = conn.execute(
                """SELECT s.headline, s.body, s.model, s.verified, c.lane, c.score
                   FROM summaries s JOIN clusters c ON c.id = s.cluster_id
                   WHERE c.day = ? ORDER BY c.score DESC""",
                (day,),
            ).fetchall()
            for r in rows:
                print(f"\n[{r['lane']}] {r['headline']}  (verified={r['verified']}, model={r['model']})")
                if r["body"]:
                    print(f"  {r['body']}")


if __name__ == "__main__":
    raise SystemExit(_cli())
