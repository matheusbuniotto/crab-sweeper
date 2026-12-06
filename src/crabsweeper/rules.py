"""Review rules are a deploy-time input: a local file or folder, never shipped in the package.

`REVIEW_RULES_PATH` names a markdown file, or a directory whose `*.md` files are joined in
name order. Unset, or pointing at nothing, the reviewer runs without extra rules and says so
once. A path that exists but cannot be read stops startup, so a broken mount is not silent.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path

RULES_ENV = "REVIEW_RULES_PATH"

logger = logging.getLogger("crabsweeper")


class RulesError(RuntimeError):
    """The configured rules path exists but cannot be read."""


def rules_from_env(env: Mapping[str, str]) -> str:
    raw = env.get(RULES_ENV, "").strip()
    if not raw:
        logger.warning("review rules: none (%s is unset)", RULES_ENV)
        return ""
    return load_rules(Path(raw).expanduser())


def load_rules(path: Path) -> str:
    if not path.exists():
        logger.warning("review rules: none (%s=%s does not exist)", RULES_ENV, path)
        return ""
    files = _rule_files(path)
    try:
        texts = [file.read_text(encoding="utf-8").strip() for file in files]
    except (OSError, UnicodeDecodeError) as exc:
        raise RulesError(f"{RULES_ENV}={path} is not readable: {exc}") from exc
    rules = "\n\n".join(text for text in texts if text)
    if not rules:
        logger.warning("review rules: none (%s=%s has no rules)", RULES_ENV, path)
        return ""
    logger.warning("review rules: %d file(s) from %s=%s", len(files), RULES_ENV, path)
    return rules


def _rule_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise RulesError(f"{RULES_ENV}={path} is neither a file nor a directory")
    try:
        return sorted(item for item in path.iterdir() if item.suffix == ".md" and item.is_file())
    except OSError as exc:
        raise RulesError(f"{RULES_ENV}={path} is not readable: {exc}") from exc
