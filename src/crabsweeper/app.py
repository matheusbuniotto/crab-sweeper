"""The webhook server: verify, resolve, dispatch. Work happens in `review`."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from fastapi import APIRouter, BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

from crabsweeper.config import Settings, settings_from_env
from crabsweeper.events import parse_review_request
from crabsweeper.github import GitHub
from crabsweeper.models import ReviewRequest
from crabsweeper.review import run_review
from crabsweeper.signature import verify

logger = logging.getLogger("crabsweeper")


def create_app(env: Mapping[str, str] = os.environ) -> FastAPI:
    """Standalone server: `uvicorn --factory crabsweeper.app:create_app`."""
    app = FastAPI(title="Bug Sweeper")
    app.include_router(create_router(settings_from_env(env)))
    return app


def create_router(settings: Settings) -> APIRouter:
    """The routes, with settings bound at construction so a host can mount them anywhere."""
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, str]:
        return {
            "status": "ok",
            "github": "configured" if settings.github_configured else "unconfigured",
            "provider": "configured" if settings.provider.configured else "unconfigured",
            "reviewer": settings.reviewer,
        }

    @router.post("/webhook")
    async def webhook(
        request: Request,
        background: BackgroundTasks,
        x_github_event: str = Header(default=""),
        x_hub_signature_256: str | None = Header(default=None),
    ) -> PlainTextResponse:
        body = await request.body()
        if not verify(settings.webhook_secret, body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="bad signature")
        payload = await request.json()
        review_request = parse_review_request(x_github_event, payload, mention=settings.mention)
        if review_request is None:
            return PlainTextResponse("ignored")
        background.add_task(_review, settings, review_request)
        return PlainTextResponse("accepted")

    return router


async def _review(current: Settings, request: ReviewRequest) -> None:
    github = GitHub(app_id=current.app_id, private_key=current.private_key)
    try:
        await run_review(current, github, request)
    except Exception as exc:  # noqa: BLE001 — a webhook must never crash the server
        logger.error("review failed: %s", type(exc).__name__)  # noqa: TRY400
    finally:
        await github.aclose()
