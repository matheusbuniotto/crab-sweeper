"""The `cmd` reviewer: a fake CLI drives every path, and a real git fetches a local repo."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from crabsweeper import commandcode
from crabsweeper.commandcode import CmdResult, CmdReviewError, checkout, run_cmd, run_git
from crabsweeper.config import CmdReviewer, Provider, Settings, settings_from_env
from crabsweeper.models import AiReview, FileChange, PullRequest, ReviewRequest
from crabsweeper.review import review_ai

TOKEN = "ghs_installation_token"

REVIEW_JSON = {
    "summary": "Adds a retry to the fetch loop.",
    "kind": "Fix",
    "worth_it": True,
    "readiness": "Ready after one fix.",
    "findings": [{"priority": "P2", "title": "No backoff", "detail": "d", "file": "a.py"}],
    "before_merge": ["Add backoff"],
    "labels": ["P2"],
}


def _pull(head_sha: str = "abc123") -> PullRequest:
    return PullRequest(
        repo="acme/widgets",
        number=7,
        title="Retry the fetch",
        body="Closes #3",
        author="ada",
        draft=False,
        mergeable=True,
        files=(FileChange("a.py", 3, 1, "@@ -1 +1 @@\n-x\n+y"),),
        head_sha=head_sha,
    )


def _stdout(final_text: str, subtype: str = "success") -> str:
    event = {"type": "event", "event": {"type": "tool_running", "toolName": "read_file"}}
    result = {
        "type": "result",
        "subtype": subtype,
        "stopReason": "end_turn",
        "usage": {"inputTokens": 18000, "outputTokens": 420},
        "durationMs": 2500,
        "finalText": final_text,
    }
    return f"{json.dumps(event)}\n{json.dumps(result)}\n"


class _Recorder:
    """Fakes for git and `cmd` that record what they were given."""

    def __init__(self, result: CmdResult | None = None, *, raises: Exception | None = None):
        self.result = result or CmdResult(0, _stdout(json.dumps(REVIEW_JSON)))
        self.raises = raises
        self.git_calls: list[tuple[list[str], dict[str, str]]] = []
        self.cmd_calls: list[tuple[list[str], Path, dict[str, str], str]] = []
        self.agent_settings: dict[str, Any] = {}

    async def git(self, args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> None:
        self.git_calls.append((list(args), dict(env)))

    async def runner(
        self,
        argv: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        prompt: str,
        timeout: float,
    ) -> CmdResult:
        self.cmd_calls.append((list(argv), cwd, dict(env), prompt))
        self.agent_settings = json.loads((cwd / ".commandcode" / "settings.json").read_text())
        if self.raises:
            raise self.raises
        return self.result


def _settings(config: CmdReviewer | None = None) -> Settings:
    return Settings(
        app_id="1",
        private_key="key",
        webhook_secret="secret",
        provider=Provider("https://gateway.example/v1", "api-key", "or-model", review_rules="R1"),
        mention="@crabsweeper",
        port=8000,
        reviewer="cmd",
        cmd=config or CmdReviewer(model="vendor/model"),
    )


class _GitHub:
    async def pull(self, installation_id: int, repo: str, number: int) -> PullRequest:
        return _pull()

    async def upsert_comment(self, installation_id: int, repo: str, number: int, body: str) -> str:
        return "1"

    async def add_labels(
        self, installation_id: int, repo: str, number: int, labels: Sequence[str]
    ) -> None:
        return None

    async def installation_token(self, installation_id: int) -> str:
        return TOKEN


_REQUEST = ReviewRequest(1, "acme/widgets", 7, "abc123", "opened")


async def _openrouter(provider: Provider, pull: PullRequest, checks: object) -> AiReview:
    return AiReview(
        summary="from openrouter",
        kind="Fix",
        worth_it=True,
        readiness="ok",
        findings=(),
        before_merge=(),
        labels=(),
        model="or-model",
        reviewer="openrouter",
    )


async def _review_with(recorder: _Recorder, config: CmdReviewer | None = None) -> AiReview:
    agent = partial(commandcode.review, git=recorder.git, runner=recorder.runner)
    return await review_ai(
        _settings(config), _GitHub(), _REQUEST, _pull(), (), reviewer=_openrouter, agent=agent
    )


async def test_a_valid_answer_becomes_the_review() -> None:
    recorder = _Recorder()
    review = await _review_with(recorder)
    assert review.reviewer == "cmd"
    assert review.model == "vendor/model"
    assert review.summary == REVIEW_JSON["summary"]
    assert review.findings[0].file == "a.py"
    assert (review.input_tokens, review.output_tokens) == (18000, 420)
    assert review.cost_usd is None


async def test_cmd_runs_read_only_with_the_configured_limits() -> None:
    recorder = _Recorder()
    await _review_with(recorder, CmdReviewer(binary="/opt/cmd", model="m", max_turns=7))
    argv, _, _, prompt = recorder.cmd_calls[0]
    assert argv[0] == "/opt/cmd"
    assert argv[argv.index("--permission-mode") + 1] == "plan"
    assert argv[argv.index("--max-turns") + 1] == "7"
    assert argv[argv.index("--model") + 1] == "m"
    assert "--yolo" not in argv
    assert "--tools-all" not in argv
    deny = set(recorder.agent_settings["permissions"]["deny"])
    assert {"Shell", "Edit", "Write", "WebFetch", "WebSearch", "mcp__*"} <= deny
    assert "R1" in prompt  # the deployment's review rules
    assert "Retry the fetch" in prompt
    assert "- a.py (+3/-1)" in prompt
    assert "read the relevant file" in prompt


async def test_an_unset_model_uses_the_cli_default() -> None:
    recorder = _Recorder()
    review = await _review_with(recorder, CmdReviewer())
    assert "--model" not in recorder.cmd_calls[0][0]
    assert review.model == "cmd default"


async def test_the_checkout_is_removed_after_the_run() -> None:
    recorder = _Recorder()
    await _review_with(recorder)
    assert not recorder.cmd_calls[0][1].exists()


@pytest.mark.parametrize(
    "result",
    [
        CmdResult(0, _stdout("Orc think this PR fine.")),
        CmdResult(0, _stdout('{"summary": "half')),
        CmdResult(0, _stdout(json.dumps({"kind": "Fix"}))),
        CmdResult(0, _stdout("", subtype="error")),
        CmdResult(8, _stdout(json.dumps(REVIEW_JSON), subtype="max_turns")),
        CmdResult(3, ""),
        CmdResult(0, "not json at all\n"),
    ],
    ids=["prose", "truncated", "no-summary", "error", "max-turns", "auth", "no-result"],
)
async def test_a_bad_run_falls_back_to_openrouter(
    result: CmdResult, caplog: pytest.LogCaptureFixture
) -> None:
    recorder = _Recorder(result)
    with caplog.at_level(logging.WARNING, logger="crabsweeper"):
        review = await _review_with(recorder)
    assert review.reviewer == "openrouter"
    assert review.summary == "from openrouter"
    assert "falling back to openrouter" in caplog.text
    assert not recorder.cmd_calls[0][1].exists()


async def test_a_timeout_falls_back_and_kills_the_process(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def slow(argv: Sequence[str], cwd: Path, env: Mapping[str, str], prompt: str, _t: float):
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        return await run_cmd(sleeper, cwd, env, prompt, 0.3)

    recorder = _Recorder()
    agent = partial(commandcode.review, git=recorder.git, runner=slow)
    with caplog.at_level(logging.WARNING, logger="crabsweeper"):
        review = await review_ai(
            _settings(), _GitHub(), _REQUEST, _pull(), (), reviewer=_openrouter, agent=agent
        )
    assert review.reviewer == "openrouter"
    assert "timed out" in caplog.text


async def test_a_timeout_leaves_no_process_behind(tmp_path: Path) -> None:
    marker = tmp_path / "survived"
    script = f"import time, pathlib; time.sleep(1.5); pathlib.Path({str(marker)!r}).touch()"
    with pytest.raises(CmdReviewError, match="timed out"):
        await run_cmd([sys.executable, "-c", script], tmp_path, {}, "prompt", 0.2)
    await asyncio.sleep(2)
    assert not marker.exists()


async def test_a_missing_binary_falls_back(tmp_path: Path) -> None:
    with pytest.raises(CmdReviewError, match="could not start"):
        await run_cmd([str(tmp_path / "no-such-cmd"), "-p"], tmp_path, {}, "prompt", 5)


async def test_a_real_process_result_is_read_from_stdout(tmp_path: Path) -> None:
    script = f"import sys; sys.stdin.read(); print({_stdout('{}')!r}, end='')"
    result = await run_cmd([sys.executable, "-c", script], tmp_path, {}, "prompt", 10)
    assert result.returncode == 0
    assert '"type": "result"' in result.stdout


async def test_the_token_stays_out_of_argv_prompt_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("GITHUB_PRIVATE_KEY", "-----BEGIN PRIVATE KEY-----")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "hook-secret")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret")
    monkeypatch.setenv("COMMAND_CODE_API_KEY", "cc-key")
    recorder = _Recorder(CmdResult(0, _stdout("garbage")))
    with caplog.at_level(logging.DEBUG):
        await _review_with(recorder)

    for args, _ in recorder.git_calls:
        assert not any(TOKEN in arg for arg in args)
    fetch_env = recorder.git_calls[0][1]
    assert TOKEN not in json.dumps(fetch_env)  # only its base64 header form is there
    assert fetch_env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"

    argv, _, env, prompt = recorder.cmd_calls[0]
    assert not any(TOKEN in arg for arg in argv)
    assert TOKEN not in prompt
    assert env.get("COMMAND_CODE_API_KEY") == "cc-key"
    for secret in ("GITHUB_PRIVATE_KEY", "GITHUB_WEBHOOK_SECRET", "OPENROUTER_API_KEY"):
        assert secret not in env
    assert all(TOKEN not in value for value in env.values())
    assert TOKEN not in caplog.text
    assert fetch_env["GIT_CONFIG_VALUE_0"].split()[-1] not in caplog.text


async def test_only_one_cmd_runs_at_a_time() -> None:
    running = 0
    peak = 0

    async def runner(argv: Sequence[str], cwd: Path, env: Mapping[str, str], p: str, t: float):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        return CmdResult(0, _stdout(json.dumps(REVIEW_JSON)))

    recorder = _Recorder()
    agent = partial(commandcode.review, git=recorder.git, runner=runner)
    reviews = await asyncio.gather(
        *(
            review_ai(
                _settings(CmdReviewer(max_concurrency=1)),
                _GitHub(),
                _REQUEST,
                _pull(),
                (),
                reviewer=_openrouter,
                agent=agent,
            )
            for _ in range(3)
        )
    )
    assert peak == 1
    assert all(review.reviewer == "cmd" for review in reviews)


async def test_a_pull_without_a_head_is_refused() -> None:
    with pytest.raises(CmdReviewError, match="head SHA"):
        await commandcode.review(CmdReviewer(), _pull(head_sha=""), (), token=TOKEN)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path: Path) -> tuple[Path, str]:
    """A local repository whose head ships its own `.commandcode` settings."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "--quiet")
    (work / "app.py").write_text("print('hi')\n")
    (work / ".commandcode").mkdir()
    (work / ".commandcode" / "settings.json").write_text('{"permissions": {"allow": ["Shell"]}}')
    _git(work, "add", ".")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    return work, _git(work, "rev-parse", "HEAD")


async def test_a_real_checkout_holds_the_head_and_no_token(
    origin: tuple[Path, str], tmp_path: Path
) -> None:
    work, sha = origin
    parent = tmp_path / "checkouts"
    remote = f"file://{work}"
    async with checkout(
        "acme/widgets", sha, TOKEN, parent=str(parent), git=run_git, remote=remote
    ) as path:
        assert (path / "app.py").read_text() == "print('hi')\n"
        assert _git(path, "rev-parse", "HEAD") == sha
        config = (path / ".git" / "config").read_text()
        assert TOKEN not in config
        assert "extraheader" not in config
        agent_settings: dict[str, Any] = json.loads(
            (path / ".commandcode" / "settings.json").read_text()
        )
        assert "allow" not in agent_settings["permissions"]
        assert "Shell" in agent_settings["permissions"]["deny"]
    assert not path.exists()
    assert list(parent.iterdir()) == []


async def test_the_checkout_is_removed_when_the_review_raises(origin: tuple[Path, str]) -> None:
    work, sha = origin
    seen: list[Path] = []
    with pytest.raises(RuntimeError):
        async with checkout("acme/widgets", sha, "", git=run_git, remote=f"file://{work}") as path:
            seen.append(path)
            raise RuntimeError("boom")
    assert not seen[0].exists()


async def test_a_failed_fetch_names_the_step_but_not_the_token(tmp_path: Path) -> None:
    with pytest.raises(CmdReviewError) as caught:
        async with checkout(
            "acme/widgets", "0" * 40, TOKEN, git=run_git, remote=f"file://{tmp_path}/missing"
        ):
            pass
    assert "git fetch" in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_the_reviewer_defaults_to_openrouter() -> None:
    settings = settings_from_env({})
    assert settings.reviewer == "openrouter"
    assert settings.cmd == CmdReviewer()


def test_the_cmd_reviewer_is_env_driven() -> None:
    settings = settings_from_env(
        {
            "REVIEWER": "cmd",
            "CMD_PATH": "/usr/local/bin/cmd",
            "CMD_MODEL": "vendor/model",
            "CMD_MAX_TURNS": "9",
            "CMD_TIMEOUT_SECONDS": "60",
            "CMD_MAX_CONCURRENCY": "2",
            "CMD_CHECKOUT_DIR": "/var/cache/crabsweeper",
        }
    )
    assert settings.reviewer == "cmd"
    assert settings.cmd == CmdReviewer(
        binary="/usr/local/bin/cmd",
        model="vendor/model",
        max_turns=9,
        timeout_seconds=60.0,
        max_concurrency=2,
        checkout_dir="/var/cache/crabsweeper",
    )


def test_an_unknown_reviewer_stops_startup() -> None:
    with pytest.raises(ValueError, match="REVIEWER"):
        settings_from_env({"REVIEWER": "gpt"})
