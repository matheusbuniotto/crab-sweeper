"""The repository is public; its docs must not name private repositories or their code.

Real eval cases live in a private repository (see docs/self-improvement.md). These tests
fail if a private repo name, file, agent name, commit or PR number leaks into the docs.
"""

from pathlib import Path

import pytest

from private_names import leaks, term_hash

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_DOCS = sorted([ROOT / "README.md", *(ROOT / "docs").rglob("*.md")])


@pytest.mark.parametrize("path", PUBLIC_DOCS, ids=lambda path: path.name)
def test_public_docs_name_no_private_repository(path: Path) -> None:
    found = leaks(path.read_text(encoding="utf-8"))
    assert not found, f"{path.relative_to(ROOT)} names private terms: {sorted(found)}"


def test_the_self_improvement_plan_is_checked() -> None:
    assert ROOT / "docs" / "self-improvement.md" in PUBLIC_DOCS


@pytest.mark.parametrize(
    "text",
    [
        "see secret-repo for details",
        "the case secret-repo-api#41 failed",
        "fixed in Secret_Repo",
        "head deadbeef0123456789",
        "the bug in PR 41",
        "path src/pkg/secret.py",
    ],
)
def test_the_detector_finds_aterm_hashed_term(text: str) -> None:
    hashes = {term_hash(term) for term in ("secret-repo", "deadbeef", "pr41", "secret.py")}
    assert leaks(text, hashes)


def test_the_detector_ignores_unlisted_terms() -> None:
    hashes = {term_hash("secret-repo")}
    assert not leaks("a public repo with a secret and a repo", hashes)
