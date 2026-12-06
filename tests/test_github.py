"""The REST client reads a pull's head SHA, which mention-triggered reviews depend on."""

from typing import Any

import httpx

from crabsweeper.github import GitHub


def _pull_json() -> dict[str, Any]:
    return {
        "title": "t",
        "body": "",
        "user": {"login": "ada"},
        "draft": False,
        "mergeable": True,
        "head": {"sha": "def4567890abcdef1234"},
    }


async def test_pull_reads_the_head_sha_from_the_api() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/app/installations/7/access_tokens":
            return httpx.Response(201, json={"token": "t"})
        if request.url.path == "/repos/acme/widgets/pulls/42":
            return httpx.Response(200, json=_pull_json())
        if request.url.path == "/repos/acme/widgets/pulls/42/files":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={})

    client = httpx.AsyncClient(
        base_url="https://api.github.test", transport=httpx.MockTransport(handler)
    )
    github = GitHub(app_id="1", private_key="", client=client)
    github._jwt = lambda: "jwt"  # type: ignore[method-assign]
    try:
        pull = await github.pull(7, "acme/widgets", 42)
    finally:
        await github.aclose()
    assert pull.head_sha == "def4567890abcdef1234"
    assert "/repos/acme/widgets/pulls/42" in seen
