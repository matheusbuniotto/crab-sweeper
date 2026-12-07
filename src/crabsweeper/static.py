"""Static checks as evidence: run cheap linters on base and head, keep only new issues.

Nothing here executes pull request code. The tools only parse files: `ruff check` with its
own defaults (`--isolated`, so a PR's config cannot point it elsewhere), `terraform fmt
-check` (no init, no providers, no network), and `shellcheck --norc` (no `source` following).
A tool runs only when it is installed and the pull request touches files it understands.
Each run has a timeout and an output cap; any failure becomes a note, never an exception.

The same module enforces the evidence rule: a P0, P1, or P2 finding must cite a line quoted
from the code at its file and line, or a static-check result; otherwise it becomes P3.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from crabsweeper.commandcode import GitRunner, checkout, run_git
from crabsweeper.config import StaticChecks
from crabsweeper.models import AiReview, Finding, PullRequest, StaticIssue, StaticReport

MAX_OUTPUT_BYTES = 1_000_000
MAX_FILES_PER_TOOL = 100
MAX_SOURCE_BYTES = 512_000
MAX_PROMPT_ISSUES = 40
QUOTE_WINDOW = 3
MIN_QUOTE_CHARS = 4
EVIDENCED = frozenset({"P0", "P1", "P2"})
TOOL_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")

EVIDENCE_RULE = """# Evidence rule
Every P0, P1, or P2 finding must set "file", "line", and an "evidence" string. The evidence is
either one line quoted verbatim from the code at that file and line, or a result from the
"Static checks" section cited as "<tool> <code>" (for example "ruff F821"). A P0, P1, or P2
finding without such evidence is downgraded to P3 automatically."""


@dataclass(frozen=True, slots=True)
class ToolResult:
    returncode: int
    stdout: str
    stderr: str


class ToolError(RuntimeError):
    """A tool timed out, printed too much, or could not start; the reason is safe to show."""


ToolRunner = Callable[[Sequence[str], Path, float], Awaitable[ToolResult]]
Parser = Callable[[ToolResult, Path], list[StaticIssue]]


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    binary: str
    suffixes: tuple[str, ...]
    argv: Callable[[str, Sequence[str]], list[str]]
    parse: Parser
    per_file: bool = False


# --- the tools -------------------------------------------------------------------------


def _ruff_argv(binary: str, files: Sequence[str]) -> list[str]:
    return [
        binary,
        "check",
        "--isolated",
        "--no-cache",
        "--select",
        "E9,F",
        "--output-format",
        "json",
        "--exit-zero",
        "--",
        *files,
    ]


def _parse_ruff(result: ToolResult, root: Path) -> list[StaticIssue]:
    return [
        StaticIssue(
            tool="ruff",
            file=_relative(str(item.get("filename") or ""), root),
            line=_int((item.get("location") or {}).get("row")),
            code=str(item.get("code") or "syntax"),
            message=str(item.get("message") or ""),
        )
        for item in _json_list(result.stdout, "ruff")
    ]


def _shellcheck_argv(binary: str, files: Sequence[str]) -> list[str]:
    return [binary, "--norc", "--format", "json1", "--", *files]


def _parse_shellcheck(result: ToolResult, root: Path) -> list[StaticIssue]:
    try:
        data = json.loads(result.stdout or "{}")
    except ValueError as exc:
        raise ToolError("shellcheck printed no JSON") from exc
    comments = data.get("comments") if isinstance(data, dict) else None
    return [
        StaticIssue(
            tool="shellcheck",
            file=_relative(str(item.get("file") or ""), root),
            line=_int(item.get("line")),
            code=f"SC{item.get('code')}",
            message=str(item.get("message") or ""),
        )
        for item in comments or []
        if isinstance(item, dict)
    ]


def _terraform_argv(binary: str, files: Sequence[str]) -> list[str]:
    return [binary, "fmt", "-check", "-list=true", "-no-color", *files]


TF_LOCATION = re.compile(r"on (?P<file>\S+) line (?P<line>\d+)")


def _parse_terraform(result: ToolResult, root: Path) -> list[StaticIssue]:
    """Run per file: exit 3 lists it as unformatted; exit 2 is a syntax error on stderr."""
    if result.returncode == 0:
        return []
    if result.returncode == 3:
        return [
            StaticIssue("terraform", _relative(name, root), None, "fmt", "not in canonical format")
            for name in result.stdout.split()
        ]
    errors = [line for line in result.stderr.splitlines() if line.startswith("Error: ")]
    error = errors[0].removeprefix("Error: ") if errors else ""
    where = TF_LOCATION.search(result.stderr)
    if not error or where is None:
        raise ToolError(f"terraform fmt exited {result.returncode}")
    return [
        StaticIssue(
            "terraform", _relative(where["file"], root), int(where["line"]), "syntax", error
        )
    ]


TOOLS = (
    Tool("ruff", "ruff", (".py", ".pyi"), _ruff_argv, _parse_ruff),
    Tool("terraform", "terraform", (".tf", ".tfvars"), _terraform_argv, _parse_terraform, True),
    Tool("shellcheck", "shellcheck", (".sh", ".bash"), _shellcheck_argv, _parse_shellcheck),
)


# --- running them ----------------------------------------------------------------------


async def run_static_checks(
    pull: PullRequest,
    head: Path,
    base: Path | None,
    *,
    config: StaticChecks,
    runner: ToolRunner | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> StaticReport:
    """Run every relevant, installed tool on base and head and keep what is new on head."""
    if base is None:
        return StaticReport(notes=("base checkout unavailable; static checks skipped",))
    tools: list[str] = []
    new: list[StaticIssue] = []
    notes: list[str] = []
    for tool in TOOLS:
        files = [f.filename for f in pull.files if f.filename.lower().endswith(tool.suffixes)]
        binary = which(tool.binary) if files else None
        if not binary:
            if files:
                notes.append(f"{tool.name} not installed")
            continue
        try:
            after = await _run_tool(tool, binary, head, files, config, runner or run_tool)
            before = await _run_tool(tool, binary, base, files, config, runner or run_tool)
        except ToolError as exc:
            notes.append(f"{tool.name}: {exc}")
            continue
        tools.append(tool.name)
        new += new_issues(before, after)
    return StaticReport(tools=tuple(tools), new=tuple(new), notes=tuple(notes))


async def _run_tool(
    tool: Tool,
    binary: str,
    root: Path,
    files: Sequence[str],
    config: StaticChecks,
    runner: ToolRunner,
) -> list[StaticIssue]:
    present = [f"./{name}" for name in safe_files(root, files)][:MAX_FILES_PER_TOOL]
    if not present:
        return []
    batches = [[name] for name in present] if tool.per_file else [present]
    issues: list[StaticIssue] = []
    for batch in batches:
        result = await runner(tool.argv(binary, batch), root, config.timeout_seconds)
        issues += tool.parse(result, root)
    return issues


def new_issues(before: Iterable[StaticIssue], after: Iterable[StaticIssue]) -> list[StaticIssue]:
    """Issues on head beyond those already on base. Lines shift, so they are not compared."""
    seen = Counter(_key(issue) for issue in before)
    fresh: list[StaticIssue] = []
    for issue in after:
        if seen[_key(issue)] > 0:
            seen[_key(issue)] -= 1
        else:
            fresh.append(issue)
    return fresh


def _key(issue: StaticIssue) -> tuple[str, str, str, str]:
    return issue.tool, issue.file, issue.code, issue.message


def safe_files(root: Path, names: Iterable[str]) -> list[str]:
    """Regular files inside `root`; symlinks and paths escaping it are skipped."""
    resolved_root = root.resolve()
    kept: list[str] = []
    for name in names:
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(resolved_root):
            continue
        kept.append(name)
    return kept


Sources = Mapping[str, "str | None"]


def read_sources(root: Path, names: Iterable[str]) -> dict[str, str | None]:
    """The head text of files, to check quoted evidence against. `None`: too large to read."""
    sources: dict[str, str | None] = {}
    for name in safe_files(root, names):
        path = root / name
        too_large = path.stat().st_size > MAX_SOURCE_BYTES
        sources[name] = None if too_large else path.read_text(encoding="utf-8", errors="replace")
    return sources


async def run_tool(argv: Sequence[str], cwd: Path, timeout: float) -> ToolResult:
    """Run one tool with a minimal environment, a timeout, and an output cap."""
    env = {key: os.environ[key] for key in TOOL_ENV_KEYS if key in os.environ}
    env |= {"CHECKPOINT_DISABLE": "1", "TF_IN_AUTOMATION": "1", "TF_CLI_CONFIG_FILE": os.devnull}
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise ToolError(f"could not start ({type(exc).__name__})") from exc
    try:
        stdout, stderr = await asyncio.wait_for(
            asyncio.gather(_read_capped(process.stdout), _read_capped(process.stderr)), timeout
        )
        await asyncio.wait_for(process.wait(), timeout)
    except TimeoutError as exc:
        raise ToolError(f"timed out after {timeout:.0f}s") from exc
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
    return ToolResult(process.returncode or 0, stdout, stderr)


async def _read_capped(stream: asyncio.StreamReader | None) -> str:
    data = b""
    while stream is not None and (chunk := await stream.read(65536)):
        data += chunk
        if len(data) > MAX_OUTPUT_BYTES:
            raise ToolError(f"printed more than {MAX_OUTPUT_BYTES} bytes")
    return data.decode(errors="replace")


# --- the hook the cmd reviewer calls in its checkout --------------------------------


class StaticEvidence:
    """Called with the head checkout: checks out the base, runs the tools, keeps the report.

    The cmd reviewer awaits it before it starts the agent and adds the returned text to the
    prompt. `report` and `sources` stay here for the comment and the evidence rule, even if
    the agent fails afterwards and the review falls back to another reviewer. When the agent
    answers, `after` reads every file its findings cite (the agent may cite files the pull
    request does not touch) and marks `sources` complete.
    """

    def __init__(
        self,
        config: StaticChecks,
        pull: PullRequest,
        token: Callable[[], Awaitable[str]],
        *,
        checkout_dir: str = "",
        git: GitRunner | None = None,
        runner: ToolRunner | None = None,
    ) -> None:
        self._config = config
        self._pull = pull
        self._token = token
        self._checkout_dir = checkout_dir
        self._git = git or run_git
        self._runner = runner
        self.report: StaticReport | None = None
        self.sources: dict[str, str | None] = {}
        self.complete = False

    def after(self, head: Path, review: AiReview) -> None:
        cited = {f.file for f in review.findings if f.file and f.file not in self.sources}
        self.sources |= read_sources(head, sorted(cited))
        self.complete = True

    async def __call__(self, head: Path) -> str:
        names = [change.filename for change in self._pull.files]
        self.sources = read_sources(head, names)
        try:
            self.report = await self._collect(head)
        except Exception as exc:  # noqa: BLE001 — static checks must never sink a review
            self.report = StaticReport(notes=(f"static checks failed ({type(exc).__name__})",))
        return prompt_section(self.report)

    async def _collect(self, head: Path) -> StaticReport:
        if not self._pull.base_sha:
            return await run_static_checks(self._pull, head, None, config=self._config)
        async with checkout(
            self._pull.repo,
            self._pull.base_sha,
            await self._token(),
            parent=self._checkout_dir,
            git=self._git,
        ) as base:
            return await run_static_checks(
                self._pull, head, base, config=self._config, runner=self._runner
            )


# --- the prompt section ----------------------------------------------------------------


def prompt_section(report: StaticReport) -> str:
    ran = ", ".join(report.tools) or "none"
    lines = [f"# Static checks (new on head vs base; tools run: {ran})"]
    lines += [f"- {_cite(issue)}: {issue.message}" for issue in report.new[:MAX_PROMPT_ISSUES]]
    if not report.new:
        lines.append("- no new issues")
    lines += [f"- note: {note}" for note in report.notes]
    return "\n".join(lines)


def _cite(issue: StaticIssue) -> str:
    where = f"{issue.file}:{issue.line}" if issue.line else issue.file
    return f"{issue.tool} {issue.code} at {where}"


# --- the evidence rule -----------------------------------------------------------------


def enforce_evidence(
    ai: AiReview,
    pull: PullRequest,
    report: StaticReport | None,
    sources: Sources,
    *,
    complete: bool = False,
) -> AiReview:
    """Downgrade P0 to P2 findings that cite neither quoted code nor a static-check result.

    `sources` holds head texts from a checkout; `complete` says it holds every cited file
    that exists there. Otherwise a quote on a file with no source and no patch cannot be
    checked: the finding keeps its priority with a note instead of being downgraded.
    """
    findings = tuple(_checked(f, pull, report, sources, complete) for f in ai.findings)
    if findings == ai.findings:
        return ai
    kept = {f.priority for f in findings}
    labels = tuple(
        label
        for label in ai.labels
        if label.strip().upper() not in EVIDENCED or label.strip().upper() in kept
    )
    return replace(ai, findings=findings, labels=labels)


def _checked(
    finding: Finding,
    pull: PullRequest,
    report: StaticReport | None,
    sources: Sources,
    complete: bool,
) -> Finding:
    if finding.priority not in EVIDENCED or cites_static(finding, report):
        return finding
    quoted = quotes_code(finding, pull, sources, complete=complete)
    if quoted:
        return finding
    if quoted is None:
        note = "(Evidence not verifiable: no readable source for the cited file.)"
        return replace(finding, detail=f"{finding.detail} {note}".strip())
    note = f"(Downgraded from {finding.priority}: no cited evidence.)"
    return replace(finding, priority="P3", detail=f"{finding.detail} {note}".strip())


def cites_static(finding: Finding, report: StaticReport | None) -> bool:
    evidence = (finding.evidence or "").lower()
    if not evidence or report is None:
        return False
    return any(
        issue.tool in evidence
        and issue.code.lower() in evidence
        and (finding.file == issue.file or issue.file.lower() in evidence)
        for issue in report.new
    )


def quotes_code(
    finding: Finding, pull: PullRequest, sources: Sources, *, complete: bool = False
) -> bool | None:
    """The evidence is a quote found near `file:line` in the head, or in the file's diff.

    `None` means it cannot be checked: the file is too large, or there is neither a head
    text nor a patch for it and the sources are not complete.
    """
    quote = _normal(finding.evidence or "")
    if len(quote) < MIN_QUOTE_CHARS or not finding.file or not finding.line:
        return False
    if finding.file in sources:
        source = sources[finding.file]
        if source is None:
            return None
        lines = source.splitlines()
        start = max(0, finding.line - 1 - QUOTE_WINDOW)
        window = lines[start : finding.line + QUOTE_WINDOW]
        return any(quote in _normal(line) for line in window) or quote in _normal(" ".join(window))
    if complete:
        return False
    patch = next((f.patch for f in pull.files if f.filename == finding.file), "")
    if not patch:
        return None
    return quote in _normal(" ".join(_patch_lines(patch)))


def _patch_lines(patch: str) -> list[str]:
    return [line[1:] for line in patch.splitlines() if line and not line.startswith("@@")]


def _normal(text: str) -> str:
    stripped = text.strip().strip("`\"'").strip()
    return " ".join(stripped.split())


# --- helpers ---------------------------------------------------------------------------


def _relative(name: str, root: Path) -> str:
    path = Path(name)
    if path.is_absolute():
        with suppress(ValueError):
            return path.resolve().relative_to(root.resolve()).as_posix()
        return name
    return name.removeprefix("./")


def _json_list(text: str, tool: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text or "[]")
    except ValueError as exc:
        raise ToolError(f"{tool} printed no JSON") from exc
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _int(value: object) -> int | None:
    return value if isinstance(value, int) else None
