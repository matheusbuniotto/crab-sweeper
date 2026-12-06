#!/usr/bin/env python
"""Dry-run a review: fetch a PR, run both halves, print the comment. Posts nothing.

Usage: uv run python scripts/dry_run.py <owner/repo> <number>
Honors REVIEWER=cmd (falling back to OpenRouter) exactly like the server.
"""

from __future__ import annotations

import asyncio
import os
import sys

from crabsweeper.checks import run_checks
from crabsweeper.config import settings_from_env
from crabsweeper.github import GitHub
from crabsweeper.models import Review, ReviewRequest
from crabsweeper.render import render
from crabsweeper.review import review_ai


def _load_env(path: str = ".env") -> None:
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


async def main(repo: str, number: int) -> None:
    _load_env()
    settings = settings_from_env(os.environ)
    github = GitHub(app_id=settings.app_id, private_key=settings.private_key)
    try:
        installation = await github.installation_id(repo)
        pull = await github.pull(installation, repo, number)
        request = ReviewRequest(
            installation_id=installation,
            repo=repo,
            number=number,
            head_sha=pull.head_sha,
            action="dry-run",
        )
        checks = run_checks(pull)
        ai = await review_ai(settings, github, request, pull, checks)
    finally:
        await github.aclose()
    print(render(Review(request=request, pull=pull, checks=checks, ai=ai)))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: dry_run.py <owner/repo> <number>")
    asyncio.run(main(sys.argv[1], int(sys.argv[2])))
