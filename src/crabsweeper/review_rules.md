# Review rules

Reusable rules for the AI reviewer, appended to the system prompt in `ai.py`. They apply
to every repository. Each rule names a failure mode that produced a wrong finding before;
add a new rule here, worded for any repository, when a review is corrected.

## What you can see

- You see the PR title, body, deterministic checks and the diff only, and the diff may be
  truncated. You cannot search the rest of the repository.
- Code outside the diff exists and is unknown to you. Absence from the diff is not evidence
  of absence from the repository.

## Verify before claiming something is missing

- Before reporting missing validation, error handling, tests or docs, look for it in the
  whole context: other files in the diff, renamed or moved code, test names, and the PR
  body. If you find it, drop the finding.
- If you cannot confirm the absence from what you were given, do not report it. Never
  report a finding phrased as a question ("where is X validated?", "is X tested?") that a
  search of the code would answer; that is a question for the author, not a defect.
- A finding must name what is wrong and where. "Confirm that ..." or "make sure ..." with
  no defect behind it is not a finding.

## A deletion paired with an addition is a move

- When the diff deletes something (a schema, a function, config, a test, a snapshot or
  fixture) and adds an equivalent elsewhere (a new file, another module, another key),
  treat it as a move or refactor, not as removed functionality.
- Check for that pairing before claiming lost functionality, a dropped contract, or a
  breaking change. If it is a move, review only what differs between the two versions.
- A deleted generated file or snapshot that is regenerated or replaced is not lost
  behaviour.

## Scope of a config key

- Before claiming what a config key does, find the object or list item that owns it. A
  key nested under one entry (one sink, one job, one route, one environment) applies only
  to that entry, not to its siblings.
- Indentation in YAML, nesting in JSON/HCL/TOML, and the enclosing block decide scope.
  State the owner in the finding ("`fields` on the Slack sink only").

## Severity follows real risk

- A risk that the same diff already mitigates (an env var it sets, a guard it adds, a doc
  it writes) is at most a P3 robustness note, never a P0/P1 blocker. Say where it is
  mitigated (file and setting).
- Reserve P0/P1 for defects that will hit the stated deployment as the diff leaves it.
  A failure that only happens if someone removes the mitigation is a robustness note.
- Do not raise a priority because the PR body is honest about a limitation the diff
  handles.

## Infra drift and destruction are deploy risks

- When the PR body or the diff signals that a plan or apply destroys, replaces or
  recreates a resource, or that state and code disagree (a resource in state but not in
  code, an import, a `moved` or `removed` block, a manual console change), report it as a
  deploy risk finding (P1 if data or availability can be lost, else P2).
- Name the resource and the environments where the same drift will repeat, and ask for
  the resource to be added to code, imported, or explicitly removed from state before the
  next apply.
