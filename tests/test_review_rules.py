"""The reusable reviewer rules ship with the package and reach the model.

There is no live-model eval here; these tests pin the guidance each past false positive
needs, so deleting or unloading a rule fails the suite.
"""

import pytest

from crabsweeper.ai import BASE_PROMPT, SYSTEM_PROMPT, load_rules


def test_the_rules_are_appended_to_the_system_prompt() -> None:
    rules = load_rules().strip()
    assert rules
    assert f"{BASE_PROMPT}\n\n{rules}" == SYSTEM_PROMPT


def test_the_persona_and_the_rules_both_reach_the_model() -> None:
    assert SYSTEM_PROMPT.startswith("You are Bug Sweeper")
    assert "orc warrior" in SYSTEM_PROMPT
    assert "# Review rules" in SYSTEM_PROMPT


@pytest.mark.parametrize(
    ("failure_mode", "phrases"),
    [
        (
            "asking where something is validated when the code already does it",
            ["Absence from the diff is not evidence", "phrased as a question"],
        ),
        (
            "reading a moved schema as removed functionality",
            ["A deletion paired with an addition is a move", "treat it as a move"],
        ),
        (
            "applying a key nested under one entry to all its siblings",
            ["Scope of a config key", "applies only to that entry"],
        ),
        (
            "blocking on a risk the same diff mitigates",
            ["already mitigates", "Say where it is mitigated"],
        ),
        (
            "missing a resource the apply destroys",
            ["Infra drift and destruction are deploy risks", "state and code disagree"],
        ),
    ],
)
def test_each_known_failure_mode_has_a_rule(failure_mode: str, phrases: list[str]) -> None:
    prompt = " ".join(SYSTEM_PROMPT.split())
    for phrase in phrases:
        assert phrase in prompt, f"no rule against {failure_mode}: {phrase!r}"


def test_the_rules_stay_repository_agnostic() -> None:
    rules = load_rules().lower()
    for specific in ("bakery", "monty", "aws-durable", "folder.py"):
        assert specific not in rules
