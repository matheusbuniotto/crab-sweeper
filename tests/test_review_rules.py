"""Review rules are a local, deploy-time input that reaches the model next to the persona.

The rules themselves are not in this repository; these tests use a fixture folder under
tests/fixtures/rules and the generic review_rules.example.md.
"""

import logging
from pathlib import Path

import pytest

from crabsweeper.ai import BASE_PROMPT, system_prompt
from crabsweeper.config import provider_from_env
from crabsweeper.rules import RULES_ENV, RulesError, load_rules, rules_from_env
from private_names import leaks

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "rules"
EXAMPLE = ROOT / "review_rules.example.md"


def test_a_directory_joins_its_markdown_files_in_name_order() -> None:
    rules = load_rules(FIXTURE)
    assert rules.index("Fixture rule one") < rules.index("Fixture rule two")
    assert "must be ignored" not in rules


def test_a_single_file_is_loaded() -> None:
    assert "Fixture rule two" in load_rules(FIXTURE / "20-severity.md")


def test_the_persona_and_the_rules_both_reach_the_model() -> None:
    provider = provider_from_env({RULES_ENV: str(FIXTURE)})
    prompt = system_prompt(provider.review_rules)
    assert prompt.startswith("You are Bug Sweeper")
    assert "orc warrior" in prompt
    assert prompt.startswith(BASE_PROMPT)
    assert "Fixture rule one" in prompt
    assert "Fixture rule two" in prompt


def test_unset_rules_run_with_the_persona_only(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="crabsweeper"):
        rules = rules_from_env({})
    assert rules == ""
    assert system_prompt(rules) == BASE_PROMPT
    assert [record.getMessage() for record in caplog.records] == [
        f"review rules: none ({RULES_ENV} is unset)"
    ]


def test_a_missing_path_runs_without_rules(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="crabsweeper"):
        assert rules_from_env({RULES_ENV: str(tmp_path / "absent")}) == ""
    assert "does not exist" in caplog.text


def test_an_unreadable_path_fails_at_startup_naming_the_variable(tmp_path: Path) -> None:
    broken = tmp_path / "rules.md"
    broken.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(RulesError, match=RULES_ENV):
        provider_from_env({RULES_ENV: str(broken)})


def test_the_example_rules_load_and_stay_generic() -> None:
    rules = load_rules(EXAMPLE)
    assert "Evidence before findings" in rules
    assert not leaks(rules), "the example names a private repository or its code"


def test_the_fixture_rules_stay_generic() -> None:
    assert not leaks(load_rules(FIXTURE))
