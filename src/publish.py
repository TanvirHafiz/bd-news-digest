"""Phase 9 publish step: mirror the rendered site into docs/ (GitHub
Pages' serving folder) and push to the public repo.

Only docs/ (rendered HTML) and output/md/ (the human-reviewed digest text)
go public — never data/digest.db or data/html_cache/, which hold full
copyrighted article text scraped for internal processing. See .gitignore.

Runs unattended as part of the daily pipeline, so failures here must never
raise past this module: a git/network hiccup should not cost the day's
already-rendered local HTML, and pipeline.py's alerting already covers
phase failures generically.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "output" / "site"
DOCS_DIR = REPO_ROOT / "docs"

# Only real dated pages and the "latest" pointer get published — never any
# other .html that happens to be sitting in output/site/ (e.g. a manually
# renamed backup copy someone left there, which happened once already).
_PUBLISHABLE_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}|index)\.html$")


def _run_git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60
    )


def mirror_to_docs() -> int:
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    count = 0
    for html_file in SITE_DIR.glob("*.html"):
        if not _PUBLISHABLE_NAME_RE.match(html_file.name):
            continue
        shutil.copy2(html_file, DOCS_DIR / html_file.name)
        count += 1
    return count


def publish(day: str) -> str:
    """Returns a short status string for logging."""
    n = mirror_to_docs()

    _run_git("add", "docs", "output/md")
    diff = _run_git("diff", "--cached", "--quiet")
    if diff.returncode == 0:
        return f"mirrored {n} html files, nothing new to commit"

    commit = _run_git("commit", "-m", f"Digest for {day}")
    if commit.returncode != 0:
        return f"mirrored {n} files but commit failed: {commit.stderr.strip()}"

    push = _run_git("push", "origin", "main")
    if push.returncode != 0:
        return f"committed but push failed: {push.stderr.strip()}"

    return f"mirrored {n} files, committed, and pushed"


if __name__ == "__main__":
    from src.cluster import current_dhaka_day

    print(publish(current_dhaka_day()))
