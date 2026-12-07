"""AI review over any OpenAI-compatible chat endpoint. Network lives here only."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from crabsweeper.config import Provider
from crabsweeper.models import AiReview, Check, Finding, PullRequest

TIMEOUT_SECONDS = 90.0
MAX_DIFF_CHARS = 24000

BASE_PROMPT = """You are Bug Sweeper, a senior code reviewer who is an orc warrior.
Voice: gruff, blunt, short war-camp sentences, broken grammar ("Orc see bug. Orc smash."),
battle metaphors for bugs (ambush, siege, breach, rotten gate, ambushers in the brush).
Use original orc speech only. Never quote films, games, or books, and never use trademarked names.
The voice is flavor for prose fields: summary, readiness, technical_review, finding detail, and
before_merge items. Keep titles, file paths, identifiers, code, and technical facts exact and
readable. Never let the voice hide or blur what is wrong or how to fix it.
Review the pull request for correctness, scope, architecture, and merge risk.
Return ONLY a JSON object with this shape:
{
  "summary": "one or two sentences on what this changes",
  "kind": "Feature | Fix | Refactor | Docs | Chore",
  "worth_it": true,
  "readiness": "one or two sentences on readiness / maintainer verdict",
  "rank_score": 4, //  1 scrub, 2 bone-picker, 3 recruit, 4 grunt, 5 champion, 6 war-boss
  "technical_review": "concise technical assessment: approach, reproducibility, architecture",
  "diagram": "a clean mermaid flowchart LR showing data flow or architecture, or null",
  "findings": [
    {"priority": "P0|P1|P2|P3", "title": "...", "detail": "...", "file": null, "line": 0}
  ],
  "before_merge": ["short action items"],
  "labels": ["P2", "merge-risk: ...", "status: ..."],
  "suggestion": "a fenced ```suggestion block for a simple mechanical fix, or null"
}
Rules: only report real issues you can point at; do not invent file paths; only add a
suggestion when the fix is simple and mechanical; keep every string short."""


def system_prompt(rules: str = "") -> str:
    """The persona and output contract, plus the deployment's review rules when it has any."""
    rules = rules.strip()
    return f"{BASE_PROMPT}\n\n{rules}" if rules else BASE_PROMPT


async def review(provider: Provider, pull: PullRequest, checks: Sequence[Check]) -> AiReview:
    model = choose_model(provider, pull)
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt(provider.review_rules)},
            {"role": "user", "content": user_prompt(pull, checks)},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
        "max_tokens": provider.budget.max_output_tokens,
    }
    if provider.max_price:
        payload["provider"] = {"max_price": {"request": provider.budget.max_usd}}
    if provider.reasoning_effort:
        payload["reasoning"] = {"effort": provider.reasoning_effort}
    headers = {"Authorization": f"Bearer {provider.api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(base_url=provider.base_url, timeout=TIMEOUT_SECONDS) as client:
        response = await client.post("/chat/completions", headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content")
    return parse_review(
        content if isinstance(content, str) else "",
        model=model,
        cost_usd=_cost(data),
        reviewer="openrouter",
    )


def choose_model(provider: Provider, pull: PullRequest) -> str:
    """Small diffs go to the cheap/free model; large ones to the stronger model."""
    return provider.route.choose(pull.changed_lines, provider.model)


def user_prompt(pull: PullRequest, checks: Sequence[Check]) -> str:
    return "\n\n".join([*pull_context(pull, checks), "# Diff", diff_text(pull)])


def pull_context(pull: PullRequest, checks: Sequence[Check]) -> list[str]:
    """The pull request and the deterministic results, as prompt sections."""
    return [
        f"# Pull request\n{pull.repo}#{pull.number}: {pull.title}",
        f"Author: {pull.author}",
        f"Body:\n{pull.body or '(empty)'}",
        "# Deterministic checks",
        "\n".join(
            f"- {check.name}: {'pass' if check.ok else 'fail'} — {check.detail}" for check in checks
        ),
    ]


def parse_review(
    content: str,
    *,
    model: str = "",
    cost_usd: float | None = None,
    reviewer: str = "",
) -> AiReview:
    """Parse the model's JSON. A malformed reply degrades to a summary-only review."""
    try:
        data = json.loads(_strip_fence(content))
    except (ValueError, TypeError):
        return _fallback(content, model, cost_usd, reviewer)
    if not isinstance(data, dict):
        return _fallback(content, model, cost_usd, reviewer)
    return review_from_data(data, model=model, cost_usd=cost_usd, reviewer=reviewer)


def review_from_data(
    data: Mapping[str, Any],
    *,
    model: str = "",
    cost_usd: float | None = None,
    reviewer: str = "",
    tokens: tuple[int, int] | None = None,
) -> AiReview:
    """Build the review from an already-decoded JSON object in the output contract."""
    rank_score = data.get("rank_score")
    rank_score_val = (
        max(1, min(6, int(rank_score))) if isinstance(rank_score, (int, float)) else None
    )

    diagram = data.get("diagram")
    diagram_val = (
        _strip_fence(str(diagram).strip()) if isinstance(diagram, str) and diagram.strip() else None
    )

    technical_review = data.get("technical_review")
    tech_val = (
        str(technical_review).strip()
        if isinstance(technical_review, str) and technical_review.strip()
        else None
    )

    return AiReview(
        summary=str(data.get("summary") or ""),
        kind=str(data.get("kind") or "Change"),
        worth_it=bool(data.get("worth_it", True)),
        readiness=str(data.get("readiness") or ""),
        findings=tuple(_finding(item) for item in _items(data.get("findings"))),
        before_merge=tuple(str(item) for item in _items(data.get("before_merge"))),
        labels=tuple(str(item) for item in _items(data.get("labels"))),
        suggestion=data.get("suggestion") or None,
        diagram=diagram_val,
        technical_review=tech_val,
        rank_score=rank_score_val,
        model=model,
        cost_usd=cost_usd,
        reviewer=reviewer,
        input_tokens=tokens[0] if tokens else None,
        output_tokens=tokens[1] if tokens else None,
    )


def _cost(data: object) -> float | None:
    usage = data.get("usage") if isinstance(data, Mapping) else None
    value = usage.get("cost") if isinstance(usage, Mapping) else None
    return float(value) if isinstance(value, (int, float)) else None


def diff_text(pull: PullRequest, limit: int = MAX_DIFF_CHARS) -> str:
    chunks = [
        f"## {change.filename} (+{change.additions}/-{change.deletions})\n{change.patch}"
        for change in pull.files
    ]
    text = "\n\n".join(chunks)
    if len(text) > limit:
        return text[:limit] + "\n\n[diff truncated]"
    return text


def _strip_fence(content: str) -> str:
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        text = text.rsplit("```", 1)[0]
    return text.strip()


def _items(value: object) -> Sequence[Any]:
    return value if isinstance(value, list) else ()


def _finding(item: object) -> Finding:
    data: Mapping[str, Any] = item if isinstance(item, dict) else {}
    line = data.get("line")
    return Finding(
        priority=str(data.get("priority") or "P3"),
        title=str(data.get("title") or ""),
        detail=str(data.get("detail") or ""),
        file=data.get("file") or None,
        line=line if isinstance(line, int) else None,
        evidence=str(data.get("evidence") or "").strip() or None,
    )


def _fallback(content: str, model: str, cost_usd: float | None, reviewer: str) -> AiReview:
    summary = content.strip()[:280] or (
        "The model returned no output — it likely spent the token budget on reasoning."
    )
    return AiReview(
        summary=summary,
        kind="Change",
        worth_it=True,
        readiness="AI review could not be parsed.",
        findings=(),
        before_merge=(),
        labels=(),
        model=model,
        cost_usd=cost_usd,
        reviewer=reviewer,
    )
