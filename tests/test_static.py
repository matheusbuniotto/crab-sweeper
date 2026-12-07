"""Static checks as evidence: fakes drive the tools and git; nothing here reaches a network."""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from crabsweeper import commandcode
from crabsweeper.config import Provider, Settings, StaticChecks, settings_from_env
from crabsweeper.models import (
    AiReview,
    Check,
    FileChange,
    Finding,
    PullRequest,
    Review,
    ReviewRequest,
    StaticIssue,
    StaticReport,
)
from crabsweeper.render import render
from crabsweeper.review import run_review
from crabsweeper.static import (
    EVIDENCE_RULE,
    StaticEvidence,
    ToolError,
    ToolResult,
    enforce_evidence,
    new_issues,
    prompt_section,
    read_sources,
    run_static_checks,
    run_tool,
    safe_files,
)

CONFIG = StaticChecks(enabled=True, timeout_seconds=5.0)


def _pull(*names: str, base_sha: str = "base123", patch: str = "") -> PullRequest:
    return PullRequest(
        repo="acme/widgets",
        number=7,
        title="t",
        body="b",
        author="ada",
        draft=False,
        mergeable=True,
        files=tuple(FileChange(name, 1, 0, patch) for name in names),
        head_sha="head123",
        base_sha=base_sha,
    )


def _issue(
    file: str = "a.py", line: int = 1, code: str = "F401", msg: str = "unused"
) -> StaticIssue:
    return StaticIssue("ruff", file, line, code, msg)


def _ruff_json(*issues: tuple[str, int, str, str]) -> str:
    return json.dumps(
        [
            {"filename": f, "location": {"row": row}, "code": code, "message": msg}
            for f, row, code, msg in issues
        ]
    )


class _Tools:
    """A fake tool runner: answers per (binary, tree) and records each call."""

    def __init__(self, answers: Mapping[tuple[str, str], ToolResult]) -> None:
        self.answers = answers
        self.calls: list[tuple[list[str], Path]] = []

    async def __call__(self, argv: Sequence[str], cwd: Path, timeout: float) -> ToolResult:
        self.calls.append((list(argv), cwd))
        return self.answers[(argv[0], cwd.name)]


def _trees(tmp_path: Path, files: Mapping[str, str]) -> tuple[Path, Path]:
    head, base = tmp_path / "head", tmp_path / "base"
    for tree in (head, base):
        for name, text in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text)
    return head, base


# --- the delta ---------------------------------------------------------------------------


def test_only_issues_new_on_head_are_reported() -> None:
    before = [_issue(line=3), _issue(code="F821", msg="undefined `y`")]
    after = [_issue(line=9), _issue(code="F821", msg="undefined `y`"), _issue(code="E999")]
    assert new_issues(before, after) == [_issue(code="E999")]


def test_a_repeated_issue_counts_each_extra_copy_as_new() -> None:
    assert new_issues([_issue(line=1)], [_issue(line=1), _issue(line=8)]) == [_issue(line=8)]


def test_an_issue_fixed_on_head_is_not_reported() -> None:
    assert new_issues([_issue()], []) == []


# --- running the tools -------------------------------------------------------------------


async def test_relevant_installed_tools_run_on_base_and_head(tmp_path: Path) -> None:
    head, base = _trees(tmp_path, {"a.py": "x", "README.md": "r"})
    tools = _Tools(
        {
            ("ruff", "head"): ToolResult(0, _ruff_json(("./a.py", 2, "F821", "undefined y")), ""),
            ("ruff", "base"): ToolResult(0, "[]", ""),
        }
    )
    report = await run_static_checks(
        _pull("a.py", "README.md"),
        head,
        base,
        config=CONFIG,
        runner=tools,
        which=lambda name: name,
    )
    assert report.tools == ("ruff",)
    assert report.new == (StaticIssue("ruff", "a.py", 2, "F821", "undefined y"),)
    assert [cwd.name for _, cwd in tools.calls] == ["head", "base"]
    argv = tools.calls[0][0]
    assert "--isolated" in argv
    assert argv[-2:] == ["--", "./a.py"]


async def test_a_missing_tool_is_noted_and_irrelevant_ones_stay_silent(tmp_path: Path) -> None:
    head, base = _trees(tmp_path, {"run.sh": "echo"})
    report = await run_static_checks(
        _pull("run.sh"), head, base, config=CONFIG, runner=_Tools({}), which=lambda name: None
    )
    assert report == StaticReport(notes=("shellcheck not installed",))


async def test_a_tool_failure_becomes_a_note(tmp_path: Path) -> None:
    head, base = _trees(tmp_path, {"a.py": "x"})

    async def slow(argv: Sequence[str], cwd: Path, timeout: float) -> ToolResult:
        raise ToolError("timed out after 5s")

    report = await run_static_checks(
        _pull("a.py"), head, base, config=CONFIG, runner=slow, which=lambda name: name
    )
    assert report == StaticReport(notes=("ruff: timed out after 5s",))


async def test_no_base_means_no_delta(tmp_path: Path) -> None:
    report = await run_static_checks(_pull("a.py"), tmp_path, None, config=CONFIG)
    assert report.new == ()
    assert "base checkout unavailable" in report.notes[0]


async def test_terraform_runs_per_file_and_reads_both_failure_kinds(tmp_path: Path) -> None:
    head, base = _trees(tmp_path, {"main.tf": "x", "vars.tf": "y"})
    stderr = 'Error: Unclosed configuration block\n\n  on ./vars.tf line 4, in resource "a":\n'
    answers = {
        ("./main.tf", "head"): ToolResult(3, "main.tf\n", ""),
        ("./vars.tf", "head"): ToolResult(2, "", stderr),
        ("./main.tf", "base"): ToolResult(0, "", ""),
        ("./vars.tf", "base"): ToolResult(0, "", ""),
    }

    async def terraform(argv: Sequence[str], cwd: Path, timeout: float) -> ToolResult:
        assert argv[1:3] == ["fmt", "-check"]
        return answers[(argv[-1], cwd.name)]

    report = await run_static_checks(
        _pull("main.tf", "vars.tf"), head, base, config=CONFIG, runner=terraform, which=str
    )
    assert report.new == (
        StaticIssue("terraform", "main.tf", None, "fmt", "not in canonical format"),
        StaticIssue("terraform", "vars.tf", 4, "syntax", "Unclosed configuration block"),
    )


async def test_shellcheck_output_is_parsed(tmp_path: Path) -> None:
    head, base = _trees(tmp_path, {"run.sh": "echo $1"})
    comment = {"file": "./run.sh", "line": 2, "code": 2086, "message": "Double quote"}
    tools = _Tools(
        {
            ("shellcheck", "head"): ToolResult(1, json.dumps({"comments": [comment]}), ""),
            ("shellcheck", "base"): ToolResult(0, json.dumps({"comments": []}), ""),
        }
    )
    report = await run_static_checks(
        _pull("run.sh"), head, base, config=CONFIG, runner=tools, which=lambda name: name
    )
    assert report.new == (StaticIssue("shellcheck", "run.sh", 2, "SC2086", "Double quote"),)
    assert "--norc" in tools.calls[0][0]


def test_symlinks_and_missing_files_are_never_handed_to_a_tool(tmp_path: Path) -> None:
    (tmp_path / "real.py").write_text("x")
    (tmp_path / "link.py").symlink_to("/etc/hosts")
    assert safe_files(tmp_path, ["real.py", "link.py", "gone.py", "../escape.py"]) == ["real.py"]


async def test_a_slow_tool_is_killed_at_the_timeout(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="timed out"):
        await run_tool(["sleep", "5"], tmp_path, 0.2)


async def test_a_flood_of_output_is_capped(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="more than"):
        await run_tool(["yes"], tmp_path, 10.0)


async def test_a_missing_binary_is_a_tool_error(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="could not start"):
        await run_tool(["/nonexistent/ruff"], tmp_path, 1.0)


@pytest.mark.skipif(shutil.which("ruff") is None, reason="ruff not installed")
async def test_real_ruff_finds_only_the_new_issue(tmp_path: Path) -> None:
    head, base = _trees(tmp_path, {"a.py": "import os\n"})
    (head / "a.py").write_text("import os\nprint(y)\n")
    report = await run_static_checks(_pull("a.py"), head, base, config=CONFIG)
    assert [(i.code, i.file, i.line) for i in report.new] == [("F821", "a.py", 2)]


# --- the hook in the cmd checkout ----------------------------------------------------------


async def test_the_hook_checks_out_the_base_and_keeps_report_and_sources(tmp_path: Path) -> None:
    head = tmp_path / "head"
    head.mkdir()
    (head / "a.py").write_text("import os\nprint(y)\n")
    git_calls: list[list[str]] = []

    async def git(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> None:
        git_calls.append(list(args))
        if args[0] == "checkout":
            (cwd / "a.py").write_text("import os\n")

    async def token() -> str:
        return "ghs_token"

    hook = StaticEvidence(CONFIG, _pull("a.py"), token, checkout_dir=str(tmp_path), git=git)
    text = await hook(head)
    assert ["fetch", "--quiet", "--depth=1", "--no-tags", "origin", "base123"] in git_calls
    assert hook.sources == {"a.py": "import os\nprint(y)\n"}
    assert hook.report is not None
    if shutil.which("ruff"):
        assert "ruff F821 at a.py:2" in text
    assert text.startswith("# Static checks")


async def test_a_failing_base_checkout_is_a_note_not_an_error(tmp_path: Path) -> None:
    async def git(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> None:
        raise commandcode.CmdReviewError("git fetch exited 128")

    async def token() -> str:
        return ""

    hook = StaticEvidence(CONFIG, _pull("a.py"), token, checkout_dir=str(tmp_path), git=git)
    text = await hook(tmp_path)
    assert hook.report == StaticReport(notes=("static checks failed (CmdReviewError)",))
    assert "static checks failed" in text


def test_the_prompt_lists_new_issues_and_notes() -> None:
    text = prompt_section(StaticReport(("ruff",), (_issue(),), ("shellcheck not installed",)))
    assert "tools run: ruff" in text
    assert "- ruff F401 at a.py:1: unused" in text
    assert "- note: shellcheck not installed" in text


async def test_the_cmd_prompt_carries_the_evidence(tmp_path: Path) -> None:
    prompts: list[str] = []
    answer = {"type": "result", "subtype": "success", "finalText": json.dumps({"summary": "s"})}

    async def git(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> None:
        return None

    async def runner(
        argv: Sequence[str], cwd: Path, env: Mapping[str, str], prompt: str, timeout: float
    ) -> commandcode.CmdResult:
        prompts.append(prompt)
        return commandcode.CmdResult(0, json.dumps(answer))

    class _Evidence:
        seen: tuple[bool, str] | None = None

        async def __call__(self, head: Path) -> str:
            return "# Static checks (marker)"

        def after(self, head: Path, review: AiReview) -> None:
            self.seen = (head.is_dir(), review.summary)

    evidence = _Evidence()
    config = commandcode.CmdReviewer(checkout_dir=str(tmp_path))
    pull = _pull("a.py")
    await commandcode.review(config, pull, (), token="", git=git, runner=runner, evidence=evidence)
    assert prompts[0].endswith("# Static checks (marker)")
    # The hook sees the parsed answer while the checkout still exists.
    assert evidence.seen == (True, "s")


async def test_cited_files_outside_the_diff_are_read_from_the_checkout(tmp_path: Path) -> None:
    head = tmp_path / "head"
    (head / "infra").mkdir(parents=True)
    (head / "a.py").write_text("x = 1\n")
    (head / "infra" / "caller.py").write_text("import a\n\nprint(a.removed_name)\n")

    async def token() -> str:
        return ""

    hook = StaticEvidence(CONFIG, _pull("a.py", base_sha=""), token)
    await hook(head)
    caller = Finding("P1", "Caller breaks", "d", "infra/caller.py", 3, "print(a.removed_name)")
    made_up = Finding("P1", "Made up", "d", "infra/caller.py", 3, "print(a.other_name)")
    ghost = Finding("P2", "Ghost file", "d", "nowhere.py", 1, "print(a.removed_name)")
    hook.after(head, _ai(caller, made_up, ghost))
    assert hook.complete
    assert set(hook.sources) == {"a.py", "infra/caller.py"}

    ai = enforce_evidence(
        _ai(caller, made_up, ghost), _pull("a.py"), None, hook.sources, complete=hook.complete
    )
    assert [f.priority for f in ai.findings] == ["P1", "P3", "P3"]


async def test_the_cmd_path_keeps_a_quoted_finding_on_an_untouched_file(tmp_path: Path) -> None:
    async def git(args: Sequence[str], cwd: Path, env: Mapping[str, str]) -> None:
        if args[0] == "checkout":
            (cwd / "caller.py").write_text("import a\nprint(a.removed_name)\n")

    finding = {
        "priority": "P1",
        "title": "Caller breaks",
        "detail": "d",
        "file": "caller.py",
        "line": 2,
        "evidence": "print(a.removed_name)",
    }
    answer = {
        "type": "result",
        "subtype": "success",
        "finalText": json.dumps({"summary": "s", "findings": [finding]}),
    }

    async def runner(
        argv: Sequence[str], cwd: Path, env: Mapping[str, str], prompt: str, timeout: float
    ) -> commandcode.CmdResult:
        return commandcode.CmdResult(0, json.dumps(answer))

    async def agent(config: Any, pull: PullRequest, checks: Any, **kwargs: Any) -> AiReview:
        settings = commandcode.CmdReviewer(checkout_dir=str(tmp_path))
        return await commandcode.review(settings, pull, checks, git=git, runner=runner, **kwargs)

    github = _GitHub(_pull("a.py", base_sha=""))
    request = ReviewRequest(1, "acme/widgets", 7, "h", "opened")
    await run_review(_settings("cmd"), github, request, agent=agent)
    assert "**[P1]** Caller breaks" in github.comments[-1]


# --- the evidence rule ---------------------------------------------------------------------


def _ai(*findings: Finding, labels: tuple[str, ...] = ("P1", "bug")) -> AiReview:
    return AiReview("s", "Fix", True, "r", findings, (), labels)


SOURCE = {"a.py": "import os\n\ndef f(x):\n    return x.value\n"}


def test_a_severe_finding_without_evidence_becomes_p3() -> None:
    ai = enforce_evidence(_ai(Finding("P1", "Null deref", "x may be None")), _pull(), None, {})
    assert ai.findings[0].priority == "P3"
    assert "Downgraded from P1" in ai.findings[0].detail
    assert ai.labels == ("bug",)


def test_a_quote_found_at_the_line_keeps_the_priority() -> None:
    finding = Finding("P1", "Null deref", "d", "a.py", 4, "`return x.value`")
    ai = enforce_evidence(_ai(finding), _pull(), None, SOURCE)
    assert ai.findings == (finding,)
    assert ai.labels == ("P1", "bug")


def test_a_quote_far_from_the_cited_line_is_not_evidence() -> None:
    finding = Finding("P2", "t", "d", "a.py", 40, "return x.value")
    assert enforce_evidence(_ai(finding), _pull(), None, SOURCE).findings[0].priority == "P3"


def test_a_made_up_quote_is_not_evidence() -> None:
    finding = Finding("P2", "t", "d", "a.py", 4, "return x.missing_attr")
    assert enforce_evidence(_ai(finding), _pull(), None, SOURCE).findings[0].priority == "P3"


def test_the_diff_is_the_source_when_no_checkout_exists() -> None:
    pull = _pull("a.py", patch="@@ -1,2 +1,3 @@\n import os\n+eval(user_input)\n")
    finding = Finding("P0", "eval", "d", "a.py", 2, "eval(user_input)")
    assert enforce_evidence(_ai(finding), pull, None, {}).findings == (finding,)


def test_a_cited_static_result_is_evidence() -> None:
    report = StaticReport(("ruff",), (_issue(code="F821", msg="undefined y"),))
    finding = Finding("P1", "Undefined name", "d", "a.py", 9, "ruff F821")
    assert enforce_evidence(_ai(finding), _pull(), report, {}).findings == (finding,)


def test_a_static_citation_for_another_file_is_not_evidence() -> None:
    report = StaticReport(("ruff",), (_issue(code="F821"),))
    finding = Finding("P1", "t", "d", "b.py", 9, "ruff F821")
    pull = _pull("b.py", patch="@@ -0,0 +1 @@\n+x = 1\n")
    assert enforce_evidence(_ai(finding), pull, report, {}).findings[0].priority == "P3"


def test_without_a_checkout_or_a_patch_the_quote_is_noted_not_downgraded() -> None:
    # An untouched file, or a touched one whose patch GitHub omitted (large diff).
    for pull in (_pull("a.py", patch="@@ -1 +1 @@\n+y\n"), _pull("caller.py")):
        finding = Finding("P1", "Caller breaks", "d", "caller.py", 3, "print(a.removed_name)")
        ai = enforce_evidence(_ai(finding), pull, None, {})
        assert ai.findings[0].priority == "P1"
        assert "Evidence not verifiable" in ai.findings[0].detail
        assert ai.labels == ("P1", "bug")


def test_a_finding_without_any_evidence_is_still_downgraded_without_a_checkout() -> None:
    finding = Finding("P1", "Caller breaks", "d", "caller.py", 3)
    assert enforce_evidence(_ai(finding), _pull(), None, {}).findings[0].priority == "P3"


def test_a_file_too_large_to_read_is_noted_not_downgraded(tmp_path: Path) -> None:
    (tmp_path / "big.py").write_text("x = 1\n" * 200_000)
    sources = read_sources(tmp_path, ["big.py"])
    assert sources == {"big.py": None}
    finding = Finding("P2", "t", "d", "big.py", 3, "x = 1")
    ai = enforce_evidence(_ai(finding), _pull(), None, sources, complete=True)
    assert ai.findings[0].priority == "P2"
    assert "Evidence not verifiable" in ai.findings[0].detail


def test_p3_findings_need_no_evidence() -> None:
    ai = _ai(Finding("P3", "Nit", "d"), labels=("P3",))
    assert enforce_evidence(ai, _pull(), None, {}) is ai


# --- the comment -----------------------------------------------------------------------------


def _review(static: StaticReport | None, *findings: Finding) -> Review:
    request = ReviewRequest(1, "acme/widgets", 7, "head123", "opened")
    checks = (Check("size", True, "small"),)
    return Review(request, _pull("a.py"), checks, _ai(*findings, labels=()), static)


def test_the_comment_shows_new_static_issues_in_one_row() -> None:
    report = StaticReport(
        ("ruff",), (_issue(code="F821", msg="undefined `y` | z"),), ("shellcheck not installed",)
    )
    text = render(_review(report))
    row = next(line for line in text.splitlines() if line.startswith("| **Static checks**"))
    assert "| 1 new |" in row
    assert "ruff F821 `a.py:1` undefined 'y' / z" in row
    assert "shellcheck not installed" in row


def test_the_comment_says_when_nothing_new_was_found() -> None:
    text = render(_review(StaticReport(("ruff", "shellcheck"))))
    assert "| **Static checks** | None new | Tools run: ruff, shellcheck. |" in text


def test_the_comment_has_no_static_row_when_the_feature_is_off() -> None:
    assert "Static checks" not in render(_review(None))


def test_a_finding_shows_its_evidence() -> None:
    finding = Finding("P1", "Null deref", "d", "a.py", 4, "return `x`.value")
    assert "  Evidence: `return 'x'.value`" in render(_review(None, finding))


# --- wiring and config -----------------------------------------------------------------------


class _GitHub:
    def __init__(self, pull: PullRequest) -> None:
        self._pull = pull
        self.comments: list[str] = []
        self.labels: list[tuple[str, ...]] = []

    async def pull(self, installation_id: int, repo: str, number: int) -> PullRequest:
        return self._pull

    async def upsert_comment(self, installation_id: int, repo: str, number: int, body: str) -> str:
        self.comments.append(body)
        return "1"

    async def add_labels(
        self, installation_id: int, repo: str, number: int, labels: Sequence[str]
    ) -> None:
        self.labels.append(tuple(labels))

    async def installation_token(self, installation_id: int) -> str:
        return "ghs_token"


def _settings(reviewer: str, *, static_on: bool = True) -> Settings:
    return Settings(
        app_id="1",
        private_key="k",
        webhook_secret="s",
        provider=Provider("https://gateway.example/v1", "key", "model", review_rules="Be kind."),
        mention="@crabsweeper",
        port=8000,
        reviewer=reviewer,
        static=StaticChecks(enabled=static_on),
    )


UNBACKED = Finding("P1", "Null deref", "x may be None", "a.py", 4)


async def test_the_cmd_path_runs_the_hook_and_enforces_the_rule(tmp_path: Path) -> None:
    seen: dict[str, Any] = {}

    async def agent(*args: Any, rules: str, evidence: Any = None, **kwargs: Any) -> AiReview:
        seen["rules"] = rules
        seen["prompt"] = await evidence(tmp_path)
        return _ai(UNBACKED)

    github = _GitHub(_pull("a.py", base_sha=""))
    await run_review(
        _settings("cmd"), github, ReviewRequest(1, "acme/widgets", 7, "h", "opened"), agent=agent
    )
    assert seen["rules"].startswith("Be kind.")
    assert EVIDENCE_RULE in seen["rules"]
    assert "base checkout unavailable" in seen["prompt"]
    assert "**[P3]** Null deref" in github.comments[-1]
    assert "| **Static checks** | Not run |" in github.comments[-1]
    assert github.labels == [("bug", "status: ready")]


async def test_the_openrouter_path_gets_the_rule_but_no_tools() -> None:
    seen: dict[str, str] = {}

    async def reviewer(provider: Provider, pull: PullRequest, checks: object) -> AiReview:
        seen["rules"] = provider.review_rules
        return _ai(UNBACKED)

    github = _GitHub(_pull("a.py"))
    request = ReviewRequest(1, "acme/widgets", 7, "h", "opened")
    await run_review(_settings("openrouter"), github, request, reviewer=reviewer)
    assert EVIDENCE_RULE in seen["rules"]
    assert "static checks need REVIEWER=cmd" in github.comments[-1]
    assert "**[P3]** Null deref" in github.comments[-1]


async def test_with_the_feature_off_nothing_changes() -> None:
    seen: dict[str, str] = {}

    async def reviewer(provider: Provider, pull: PullRequest, checks: object) -> AiReview:
        seen["rules"] = provider.review_rules
        return _ai(UNBACKED)

    github = _GitHub(_pull("a.py"))
    request = ReviewRequest(1, "acme/widgets", 7, "h", "opened")
    await run_review(_settings("openrouter", static_on=False), github, request, reviewer=reviewer)
    assert seen["rules"] == "Be kind."
    assert "**[P1]** Null deref" in github.comments[-1]
    assert "Static checks" not in github.comments[-1]


def test_static_checks_default_off_and_are_env_driven() -> None:
    assert settings_from_env({}).static == StaticChecks()
    on = settings_from_env({"STATIC_CHECKS": "ON", "STATIC_CHECKS_TIMEOUT_SECONDS": "12"})
    assert on.static == StaticChecks(enabled=True, timeout_seconds=12.0)


def test_an_unknown_static_checks_value_stops_startup() -> None:
    with pytest.raises(ValueError, match="STATIC_CHECKS"):
        settings_from_env({"STATIC_CHECKS": "maybe"})
