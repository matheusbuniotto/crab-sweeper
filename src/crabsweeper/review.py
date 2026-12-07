"""Turn a review request into a posted review. The two halves meet here."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Protocol

from crabsweeper import ai as ai_module
from crabsweeper import commandcode, static
from crabsweeper.checks import run_checks
from crabsweeper.config import Provider, Settings
from crabsweeper.models import (
    AiReview,
    Check,
    PullRequest,
    Review,
    ReviewRequest,
    StaticReport,
)
from crabsweeper.render import labels_for, render, render_in_progress

logger = logging.getLogger("crabsweeper")

Reviewer = Callable[[Provider, PullRequest, Sequence[Check]], Awaitable[AiReview]]
AgentReviewer = Callable[..., Awaitable[AiReview]]


class GitHubLike(Protocol):
    async def pull(self, installation_id: int, repo: str, number: int) -> PullRequest: ...

    async def upsert_comment(
        self, installation_id: int, repo: str, number: int, body: str
    ) -> str: ...

    async def add_labels(
        self, installation_id: int, repo: str, number: int, labels: Sequence[str]
    ) -> None: ...

    async def installation_token(self, installation_id: int) -> str: ...


async def run_review(
    settings: Settings,
    github: GitHubLike,
    request: ReviewRequest,
    *,
    reviewer: Reviewer = ai_module.review,
    agent: AgentReviewer = commandcode.review,
) -> str:
    """Read the PR, run both halves, and post one updated comment plus labels."""
    pull = await github.pull(request.installation_id, request.repo, request.number)
    # Mention-triggered requests carry no head SHA (issue_comment payloads lack it),
    # so the one the pull read returns is the source of truth for them.
    request = _with_head(request, pull)
    await github.upsert_comment(
        request.installation_id,
        request.repo,
        request.number,
        render_in_progress(request),
    )
    checks = run_checks(pull)
    evidence = _static_evidence(settings, github, request, pull)
    ai = await review_ai(
        _with_evidence_rule(settings),
        github,
        request,
        pull,
        checks,
        reviewer=reviewer,
        agent=agent,
        evidence=evidence,
    )
    report = _static_report(settings, evidence)
    if settings.static.enabled:
        ai = static.enforce_evidence(
            ai,
            pull,
            report,
            evidence.sources if evidence else {},
            complete=bool(evidence and evidence.complete),
        )
    review = Review(request=request, pull=pull, checks=checks, ai=ai, static=report)
    body = render(review)
    comment_id = await github.upsert_comment(
        request.installation_id, request.repo, request.number, body
    )
    await github.add_labels(
        request.installation_id, request.repo, request.number, labels_for(review)
    )
    return comment_id


def _static_evidence(
    settings: Settings, github: GitHubLike, request: ReviewRequest, pull: PullRequest
) -> static.StaticEvidence | None:
    """Static checks run in the cmd reviewer's checkout, so only with `REVIEWER=cmd`."""
    if not (settings.static.enabled and settings.reviewer == "cmd"):
        return None

    async def token() -> str:
        return await github.installation_token(request.installation_id)

    return static.StaticEvidence(
        settings.static, pull, token, checkout_dir=settings.cmd.checkout_dir
    )


def _static_report(
    settings: Settings, evidence: static.StaticEvidence | None
) -> StaticReport | None:
    if not settings.static.enabled:
        return None
    if evidence is None:
        return StaticReport(notes=("static checks need REVIEWER=cmd; not run",))
    return evidence.report or StaticReport(notes=("not run: the checkout failed",))


def _with_evidence_rule(settings: Settings) -> Settings:
    """With static checks on, every reviewer is told to cite evidence for P0 to P2."""
    if not settings.static.enabled:
        return settings
    rules = "\n\n".join(filter(None, [settings.provider.review_rules, static.EVIDENCE_RULE]))
    return replace(settings, provider=replace(settings.provider, review_rules=rules))


def _with_head(request: ReviewRequest, pull: PullRequest) -> ReviewRequest:
    if request.head_sha or not pull.head_sha:
        return request
    return replace(request, head_sha=pull.head_sha)


async def review_ai(  # noqa: PLR0913 — the reviewers and hooks are seams for tests
    settings: Settings,
    github: GitHubLike,
    request: ReviewRequest,
    pull: PullRequest,
    checks: Sequence[Check],
    *,
    reviewer: Reviewer = ai_module.review,
    agent: AgentReviewer = commandcode.review,
    evidence: commandcode.Evidence | None = None,
) -> AiReview:
    """The `cmd` agent when selected, falling back to the OpenRouter reviewer on any failure."""
    if settings.reviewer == "cmd":
        hooks = {"evidence": evidence} if evidence is not None else {}
        try:
            token = await github.installation_token(request.installation_id)
            return await agent(
                settings.cmd,
                pull,
                checks,
                token=token,
                rules=settings.provider.review_rules,
                **hooks,
            )
        except commandcode.CmdReviewError as exc:
            logger.warning("cmd review failed (%s); falling back to openrouter", exc)
        except Exception as exc:  # noqa: BLE001 — any agent failure falls back
            logger.warning("cmd review failed (%s); falling back to openrouter", type(exc).__name__)
    return await _openrouter(settings, pull, checks, reviewer)


async def _openrouter(
    settings: Settings,
    pull: PullRequest,
    checks: Sequence[Check],
    reviewer: Reviewer,
) -> AiReview:
    if not settings.provider.configured:
        return unavailable()
    try:
        return await reviewer(settings.provider, pull, checks)
    except Exception as exc:  # noqa: BLE001 — a failed AI half must not sink the review
        logger.warning("ai review failed: %s", type(exc).__name__)
        return unavailable()


def unavailable() -> AiReview:
    return AiReview(
        summary="Deterministic checks only; no model is configured.",
        kind="Change",
        worth_it=True,
        readiness="AI review unavailable.",
        findings=(),
        before_merge=(),
        labels=(),
    )
