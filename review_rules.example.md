# Review rules

<!--
Example only. Real rules are deployment config: keep them on the machine that runs the
bot, outside this repository, and point REVIEW_RULES_PATH at the file or at a folder of
*.md files (joined in name order, e.g. 10-evidence.md, 20-severity.md).
Write each rule for any repository; name the failure mode, not the repo it came from.
-->

## Evidence before findings

- Report a defect only when the diff, the PR body or the checks show it. Absence from the
  diff is not evidence of absence from the repository.
- Do not report a finding phrased as a question the author could answer by pointing at code.

## Severity

- A risk that the same diff already mitigates is at most a P3 note; say where it is
  mitigated.
- Reserve P0/P1 for defects that will hit the deployment as the diff leaves it.

## Your team's rules

- Add rules learned from corrected reviews here, one failure mode per bullet.
