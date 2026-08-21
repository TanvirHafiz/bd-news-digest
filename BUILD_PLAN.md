# Bangladesh News Digest: Build Plan

**Project codename:** `bd-digest`
**Goal:** A single static HTML page that shows the day's most-covered, most-credible Bangladesh news, abridged, with links back to every original source. The reader should not need to open five newspapers.

**Core premise:** Coverage by multiple independent newsrooms is a proxy for credibility. This only holds if wire copy is excluded, so wire exclusion is a correctness requirement, not a preference.

---

## Architecture

```
[cron, 2x daily]
  fetch RSS  ->  SQLite  ->  filter  ->  extract text
                                              |
                                        embed + cluster
                                              |
                                            score
                                              |
                                    Ollama: summarize
                                              |
                                    write daily .md   <-- human review point
                                              |
                                    render.py (Jinja2)
                                              |
                                       index.html -> publish
```

**Division of labour**

| Component | Built by | Runs |
|---|---|---|
| Pipeline (`fetch`, `filter`, `cluster`, `score`, `summarize`) | Claude Code, once | Daily, deterministic Python |
| Ollama prompts | Claude Code, once, tuned by hand | Daily |
| `render.py` + template + CSS | Claude Code, once, iterated on demand | Daily, deterministic |
| Daily HTML page | The pipeline | Daily |

No LLM sits in the render loop. Claude Code is a build-time tool.

---

## Tech stack

- Python 3.11+
- `feedparser` (RSS), `httpx` (fetching), `trafilatura` (article extraction)
- `sqlite3` (stdlib) for all persistence
- Ollama HTTP API for embeddings and generation
- `jinja2` for rendering
- `numpy` for cosine similarity (no vector DB needed at this scale)

**Models**

- Embeddings: `bge-m3` via `/api/embed`
- Generation: benchmark `mistral-small3.2:24b` against `gemma3:27b`, pick one after Phase 6
- Hardware: RTX 3090, 24GB. Set `num_ctx` explicitly to 16384 or higher.

---

## Repository layout

```
bd-digest/
  config/
    outlets.yaml          # feeds, ownership groups, section rules
    bylines.yaml          # wire vs staff classification patterns
  src/
    db.py                 # schema + helpers
    fetch.py              # phase 1
    filter.py             # phase 2
    extract.py            # phase 3
    cluster.py            # phase 4
    score.py              # phase 5
    summarize.py          # phase 6
    write_md.py           # phase 7
    render.py             # phase 8
    pipeline.py           # orchestrator
  templates/
    index.html.j2
    style.css
  output/
    md/2026-08-15.md
    site/index.html
  data/
    digest.db
  tests/
```

---

# PHASE 0: Foundations

**Deliverables**

1. Repo scaffold as above, `pyproject.toml` or `requirements.txt`, `.env.example`
2. `config/outlets.yaml` populated
3. `src/db.py` with schema and migrations
4. `make ingest`, `make run`, `make render` targets or equivalent CLI

### SQLite schema

```sql
CREATE TABLE articles (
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

CREATE TABLE embeddings (
  article_id INTEGER PRIMARY KEY REFERENCES articles(id),
  vector     BLOB NOT NULL,  -- float32 numpy bytes
  model      TEXT NOT NULL
);

CREATE TABLE clusters (
  id           INTEGER PRIMARY KEY,
  day          TEXT NOT NULL,           -- YYYY-MM-DD (Asia/Dhaka)
  lead_title   TEXT,
  score        REAL,
  lane         TEXT,                    -- confirmed | exclusive | brief
  event_derived INTEGER DEFAULT 0,
  created_at   TEXT NOT NULL
);

CREATE TABLE cluster_members (
  cluster_id INTEGER REFERENCES clusters(id),
  article_id INTEGER REFERENCES articles(id),
  PRIMARY KEY (cluster_id, article_id)
);

CREATE TABLE summaries (
  cluster_id  INTEGER PRIMARY KEY REFERENCES clusters(id),
  headline    TEXT NOT NULL,
  body        TEXT NOT NULL,
  facts_json  TEXT,          -- extracted facts with source attribution
  model       TEXT,
  verified    INTEGER,       -- number check passed
  created_at  TEXT NOT NULL
);

CREATE INDEX idx_articles_day ON articles(published_at);
CREATE INDEX idx_articles_status ON articles(status);
```

**Acceptance:** `python -m src.db init` creates the DB. Re-running is idempotent.

---

# PHASE 1: Ingestion

**Deliverable:** `src/fetch.py` that polls all feeds and inserts new articles.

### Outlets

Target five, chosen for ownership independence:

| Outlet | Site | Ownership group |
|---|---|---|
| The Daily Star | thedailystar.net | transcom_linked |
| The Business Standard | tbsnews.net | independent_a |
| New Age | newagebd.net | independent_b |
| Dhaka Tribune | dhakatribune.com | independent_c |
| bdnews24.com | bdnews24.com | independent_d |

Optional sixth: Prothom Alo English (`en.prothomalo.com`), ownership group `transcom_linked`. If both it and The Daily Star are included, they must share an ownership group so the scorer does not treat them as two independent confirmations.

### Feed discovery task

**Do not hardcode feed URLs from memory. They change and several of these sites have moved theirs.** Phase 1 includes a discovery step:

```python
# For each outlet homepage:
# 1. Parse HTML for <link rel="alternate" type="application/rss+xml">
# 2. If none, probe: /rss.xml, /feed, /rss, /feeds/rss.xml, /rss/rss.xml
# 3. Validate with feedparser: must have >5 entries and a parseable date
# 4. Write confirmed URLs back into config/outlets.yaml
```

Run discovery once, commit the results, then re-run monthly. Log a warning if a feed returns zero new items for 24 hours, since that is how you find out a feed died.

If an outlet has no usable feed, fall back to parsing its section landing pages for article links. Keep this behind the same interface so the rest of the pipeline does not care.

### Fetch rules

- Poll every 30 minutes via cron
- `User-Agent: bd-digest/1.0 (+https://yoursite.example; contact@email)`
- Respect `robots.txt`, max 1 request per 2 seconds per domain
- Store `feed_position` (index of the item in the feed) as a prominence proxy
- Insert on `url_hash` conflict = ignore, so re-polling is free
- Never re-fetch an article body that already has `body_text`

**Acceptance:** After 24 hours of polling, `articles` holds 300 to 800 rows across five outlets with no duplicates.

---

# PHASE 2: Filtering

**Deliverable:** `src/filter.py`. Two gates: section and byline.

### Gate A: section whitelist

Include paths containing: `bangladesh`, `country`, `city`, `nation`, `politics`, `economy`, `business`, `environment`, `education`, `health`, `crime`, `law`

Exclude paths containing: `world`, `international`, `global`, `sports`, `cricket`, `football`, `entertainment`, `showbiz`, `lifestyle`, `food`, `travel`, `horoscope`, `opinion`, `editorial`

Note: opinion and editorial are excluded from the main feed. They may be revisited later as a separate side rail, but they are not news and must not enter the coverage scoring.

Keep Bangladesh-related foreign stories that carry a local byline: remittances, RMG exports to the EU or US, Rohingya, India and China relations. Rule: if the section is excluded BUT the byline is staff AND the title matches a Bangladesh-interest keyword list, keep it and tag `section='bd_interest'`.

### Gate B: byline classification

`config/bylines.yaml`:

```yaml
wire:            # weight 0.0, excluded entirely
  - "UNB"
  - "BSS"
  - "Reuters"
  - "AFP"
  - "Associated Press"
  - "\\bAP\\b"
  - "PTI"
  - "ANI"
  - "Xinhua"
  - "Anadolu"
  - "IANS"
  - "bdnews24.com/Agencies"

staff:           # weight 1.0
  - "Our Correspondent"
  - "Staff Correspondent"
  - "Senior Correspondent"
  - "Special Correspondent"
  - "District Correspondent"
  - "Star Report"
  - "TBS Report"
  - "Tribune Report"
  - "New Age Correspondent"

desk:            # weight 0.5, ambiguous
  - "Desk Report"
  - "Online Desk"
  - "News Desk"
  - "Star Digital Report"
```

Classification order: wire patterns first (an article matching any wire pattern is dropped even if it also matches staff). Then staff, then desk. A byline that is a person's name and matches nothing = `named`, weight 1.0. Empty byline = `desk`.

**Also drop wire content that slipped past the byline check:** if body text contains a leading agency dateline pattern such as `DHAKA, Aug 15 (Reuters)` or a trailing `- UNB` credit, reclassify as wire.

**Acceptance:** manually label 100 random articles. Byline classifier must reach 90%+ agreement. Log every rejection with `reject_reason` so you can audit what you are throwing away, which is how you will find the false negatives.

---

# PHASE 3: Extraction

**Deliverable:** `src/extract.py`

- `trafilatura.extract()` with `include_comments=False`, `include_tables=True`
- Per-outlet CSS selector fallback when trafilatura returns under 200 characters
- Store `word_count`. Articles under 120 words are almost always briefs or wire stubs; keep them but mark them, they belong in the "In brief" lane at most
- Cache raw HTML on disk so you never re-hit a site while debugging

**Acceptance:** 95%+ extraction success rate. Failures logged with URL for manual selector work.

---

# PHASE 4: Clustering

**Deliverable:** `src/cluster.py`

1. Embed `title + " " + first 400 words` with `bge-m3` via Ollama `/api/embed`. Store as float32 blob.
2. Compare all articles within a rolling 36-hour window. At 200 articles this is a 200x200 matrix, trivial in numpy.
3. Union-find on cosine similarity >= 0.80. Tune this threshold on real data, it is the single most impactful parameter in the system.
4. Reject clusters where all members are from the same outlet.

### Near-duplicate collapse

Even without wire copy, papers lift from each other. Within a cluster, if two articles exceed 0.92 similarity AND share a verbatim 15-word span, count them as one source.

### Event-derived detection

If three or more articles in a cluster share a verbatim quote of 10+ words attributed to the same speaker, set `event_derived = 1`. These are press-conference stories: one source event transcribed several times, not independent verification. The scorer discounts them.

**Acceptance:** run on a real day's data and eyeball 20 clusters. Over-merging (unrelated stories joined) is worse than under-merging. Tune conservatively.

---

# PHASE 5: Scoring and lane assignment

**Deliverable:** `src/score.py`

```
coverage    = sum over distinct ownership groups of
              max(byline_weight of that group's articles)

prominence  = mean of (1 - feed_position / feed_length) across members

recency     = 0.5 ** (hours_since_published / 18)

persistence = 0.15 if cluster seen in 2+ collection cycles else 0

event_penalty = 0.6 if event_derived else 1.0

score = coverage * event_penalty * (0.6 + 0.4 * prominence)
        * recency + persistence
```

Ownership groups matter: two Transcom-linked outlets contribute one unit of `coverage`, not two.

### Lane assignment

| Lane | Condition | Treatment |
|---|---|---|
| `confirmed` | 3+ independent ownership groups | Top section, 10 to 12 items, full abridgement |
| `exclusive` | 1 to 2 groups AND strong originality signals | Own section, labelled "Only in [Outlet]" |
| `brief` | Everything else above a floor score | One-line list at the bottom |

**Originality signals for the exclusive lane:** named reporter byline (not desk), word count above 600, presence of document or data references, three or more distinct named sources in the body.

The exclusive lane exists because coverage-based ranking would otherwise bury the best journalism in the country. Investigations are single-source by definition. Label them honestly as single-source rather than hiding or promoting them.

**Acceptance:** the top 10 of a real day matches what an informed reader would say the day's top 10 was. If it does not, tune before proceeding. Do not tune the summarizer to compensate for a bad ranker.

---

# PHASE 6: Summarization with Ollama

**Deliverable:** `src/summarize.py`

### Two-call pattern per cluster

**Call 1: fact extraction.** Input: all member article bodies, labelled by outlet. Output JSON:

```json
{
  "facts": [
    {"claim": "...", "sources": ["Daily Star", "TBS"], "numbers": ["৳4,200 crore"]},
    ...
  ],
  "single_sourced": [
    {"claim": "...", "source": "New Age"}
  ]
}
```

**Call 2: prose.** Input: the extracted facts only, not the raw articles. Instruction: write a headline and three to four sentences using only facts appearing in two or more sources. Omit single-sourced claims. Plain declarative news style, no editorializing, no adjectives that imply judgement.

This is where your coverage premise gets cashed in at the text level, not just in the ranking.

### Ollama call settings

```python
{
  "model": MODEL,
  "format": "json",          # call 1 only
  "keep_alive": "30m",
  "options": {
    "num_ctx": 16384,        # CRITICAL: default is 4096 and truncates silently
    "temperature": 0.2,
    "top_p": 0.9,
    "repeat_penalty": 1.05
  }
}
```

### Hallucination guard (mandatory)

After call 2:

1. Regex-extract every number, currency figure, percentage, date, proper noun and place name from the generated text
2. Assert each appears in at least one source article body
3. On failure: regenerate once with the failing token named in the prompt
4. On second failure: drop to headline-only display for that cluster and log it

This costs nothing and catches the one error type that would actually destroy the site's credibility.

### Model bake-off

Run `mistral-small3.2:24b` and `gemma3:27b` over the same 10 clusters. Score on: factual fidelity, whether it stayed within the provided facts, naturalness, and tokens per second. Pick one and record the decision in the repo.

**Acceptance:** 20 consecutive summaries with zero verification failures and no invented attributions.

---

# PHASE 7: Markdown output

**Deliverable:** `src/write_md.py` producing `output/md/YYYY-MM-DD.md`

```markdown
---
date: 2026-08-15
generated_at: 2026-08-15T18:30:00+06:00
model: mistral-small3.2:24b
story_count: 11
---

## Confirmed

### 1. [Headline in our own words]
score: 4.21 | sources: 4 | event_derived: false

Three to four sentences of abridgement.

**Sources:** [The Daily Star](url) | [TBS](url) | [New Age](url) | [Dhaka Tribune](url)

---

## Exclusive

### [Headline]
Only in **New Age** | named byline | 1,240 words

Two to three sentences.

**Source:** [New Age](url)

---

## In brief

- One-line item. [Daily Star](url), [TBS](url)
- One-line item. [bdnews24](url)
```

**This file is the human review checkpoint.** Read it before rendering. Fix, reorder, or delete anything wrong. The render step reads whatever is in the file, so hand edits survive.

**Acceptance:** the MD is readable on its own as a news digest, even before HTML.

---

# PHASE 8: HTML rendering

**Deliverable:** `src/render.py`, `templates/index.html.j2`, `templates/style.css`

- Parse the MD (frontmatter + sections) into a data structure, render with Jinja2
- Single self-contained HTML file, CSS inlined, no JS framework, no external fonts
- Must load fast on a 3G mobile connection in Bangladesh. Target under 50KB total.
- Semantic HTML, readable at 320px width
- Each story: headline, abridgement, source links row, timestamp
- Confirmed section first, then Exclusive (visually distinct, clearly labelled single-source), then In brief
- Header states plainly what the site is: original staff reporting from five Bangladeshi English dailies, wire copy excluded, ranked by breadth of independent coverage
- Footer: generation timestamp, link to yesterday's page

**Design direction:** this is a reading tool, not a magazine. Generous line height, a real reading measure of 65 to 75 characters, strong typographic hierarchy, restrained colour. Resist cards, shadows, and gradients.

**Acceptance:** Lighthouse performance above 95. Renders correctly with JS disabled.

---

# PHASE 9: Automation and publishing

**Deliverable:** `src/pipeline.py` plus scheduling

- Cron: fetch every 30 min; full pipeline at 07:00 and 19:00 Asia/Dhaka
- Pipeline is idempotent and resumable. A crash at Phase 6 must not lose Phases 1 through 5.
- Publish: git commit the output directory, push to Cloudflare Pages or Netlify
- Archive: keep every day's MD and HTML, dated URLs
- Emit your own RSS feed so the site becomes citable
- Alerting: if a run produces fewer than 5 confirmed stories, or any feed goes quiet for 24 hours, write to a log file and print loudly. Silent degradation is the main operational risk.

---

# PHASE 10: Backlog

Ordered by value, build only after v1 runs for two weeks:

1. **Story threading** across days, so a developing story shows its history
2. **Number tracker**: how a figure changed across outlets and over time
3. **Follow-up watch**: does an exclusive get picked up by others within 72 hours? Strong credibility signal derived from data you already have.
4. **Search over the archive**
5. **Bangla edition**: same pipeline, Bangla dailies. The architecture is unchanged, only feeds, byline patterns and the generation model differ.
6. **Email digest**
7. **Topic pages** (economy, politics, Dhaka city)

---

# Legal and ethical constraints

Non-negotiable, they are what make the project legitimate rather than parasitic:

- Abridgements must be original text. Never reproduce a paper's lead paragraph or any substantial passage.
- Every story links back to every source. The link is the value exchange.
- Attribute by name in the visible page, not just in the HTML.
- Respect robots.txt and rate limits. Identify the bot with working contact details.
- Publish a takedown contact and honour requests promptly.
- Never claim a story is true. The page claims only that N independent newsrooms reported it. State that distinction plainly in the header.
- Correct errors visibly rather than silently editing.

---

# Build order for Claude Code

Work phase by phase. Do not skip ahead, each phase needs real data from the one before it to tune against.

1. Phases 0 and 1 together. Then **stop and collect data for 48 hours** before writing anything else. Every parameter downstream needs real articles to tune against.
2. Phase 2, audit the rejections by hand.
3. Phase 3.
4. Phase 4, tune the similarity threshold on real clusters.
5. Phase 5, validate the top 10 against your own judgement of the day.
6. Phase 6, run the model bake-off.
7. Phases 7 and 8.
8. Phase 9.

The 48-hour data collection pause after Phase 1 is the most important instruction in this document. Everything after it is tuning, and tuning without data is guessing.
