# Bug Sweeper

A pull-request reviewer that combines **deterministic checks** with an **AI review**, and
reports them in a single, self-updating comment — plus labels. It ships as a portable GitHub
App: run it locally, on any VPS, or as a Databricks App.

```text
webhook ──▶ verify signature ──▶ deterministic checks ──▶ AI review ──▶ one comment + labels
              (HMAC-SHA256)        (diff heuristics)      (any OpenAI-  (marker-keyed,
                                                          compatible     edited in place)
                                                          gateway)
```

## What it does

- **Deterministic checks** (repo-agnostic, no code execution): linked issue, diff size,
  source-without-tests, leftover `TODO`/`FIXME` markers, credential-looking additions, and
  merge conflicts. Two of these (`secrets`, `mergeable`) **block**; the rest warn.
- **AI review**: the model reads the diff and the linked issue and returns a summary, kind,
  worth-it verdict, findings (`P0`–`P3`), a "before merge" checklist, and labels.
- **Review rules**: reviewer guidance is deployment config, not part of the package. Point
  `REVIEW_RULES_PATH` at a local markdown file, or at a folder whose `*.md` files are joined in
  name order, and it is appended to the system prompt. Start from
  [`review_rules.example.md`](review_rules.example.md). When a review is corrected, add a
  rule there, worded for any repository.
  The plan to measure and evolve these rules is in
  [`docs/self-improvement.md`](docs/self-improvement.md) (pt-BR).
- **One comment**: keyed by a hidden `<!-- crabsweeper-review -->` marker, edited in place on
  every review (no comment spam).
- **Simple fixes only**: the model may attach a `suggestion` block the author can apply with
  one click. Bug Sweeper never pushes to your branch.
- **Commands**: comment `@crabsweeper re-review` (or the configured mention) to re-run.

## Providers

Any OpenAI-compatible chat endpoint works. Two presets:

| `CRABSWEEPER_LLM_PROVIDER` | Base URL | Key env |
|---|---|---|
| `openrouter` (default) | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` or `LLM_API_KEY` |
| `opencode` (the opencode router, or any other gateway) | `LLM_BASE_URL` | `LLM_API_KEY` |

Set `LLM_MODEL` to override the model. With no key the app still posts the deterministic
review and notes that the AI half is unavailable.

### Route by diff size

Pick a cheap/free model for small diffs and a stronger one for large ones:

```bash
LLM_MODEL_SMALL=auto          # free model or auto-router
LLM_MODEL_LARGE=gpt-6-luna    # stronger model
LLM_SIZE_THRESHOLD=400        # changed lines
```

### Per-run budget

```bash
CRABSWEEPER_MAX_COST_USD=0.10   # the ceiling you want per run
LLM_MAX_OUTPUT_TOKENS=1200      # hard bound on output
LLM_REASONING_EFFORT=low        # reasoning models default to low on OpenRouter
CRABSWEEPER_ENFORCE_MAX_PRICE=true   # also send OpenRouter's per-request price cap
```

Reasoning models (like `openai/gpt-6-luna`) spend the token budget on hidden reasoning before
emitting content; on a large diff they can return an empty reply. `LLM_REASONING_EFFORT=low`
keeps that in check (set it empty to disable the field entirely).

Output tokens and diff size are hard-bounded; the actual `usage.cost` returned by the
gateway is shown in the comment footer (`cost $0.0021`). The USD ceiling is best-effort:
without per-token prices a pre-flight estimate cannot be exact.

## Repo-aware reviewer: Command Code (`cmd`)

The OpenRouter reviewer sees only the PR body and a diff cut at 24k characters, so it can
claim that something is missing when it lives in a file outside the diff. With
`REVIEWER=cmd`, Bug Sweeper hands the review to the [Command Code](https://commandcode.ai/docs)
CLI, a coding agent that reads the checked-out repository before it answers.

How a run works:

1. The PR head is fetched into a fresh temporary directory (`git init`, then
   `git fetch --depth=1 origin <head sha>` and a detached checkout). The installation token
   reaches git only as a one-off `http.extraheader` in git's environment
   (`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_0`/`GIT_CONFIG_VALUE_0`): never in argv, never in
   `.git/config`, never in logs.
2. Any `.commandcode/` folder the PR ships is replaced by settings that deny shell, edit,
   write, web, and MCP tools. `cmd -p` then runs there in `plan` (read-only) mode with
   `--max-turns`, `--no-session`, `--safe-mode`, `--no-skills`, and `--no-plugins`. The prompt
   goes in on stdin and holds the same persona and JSON contract, the deployment's review
   rules, the PR title and body, the changed files, and the diff, plus an instruction to read
   a file before calling anything missing.
3. `cmd` gets an allowlisted environment (`PATH`, `HOME`, locale, proxy,
   `COMMAND_CODE_API_KEY`, ...). The App key, webhook secret, and gateway key are not in it.
4. The final `result` line's `finalText` must parse as the review JSON. A non-zero exit, a
   timeout, a max-turns cap hit, or a bad answer logs the reason and falls back to the
   OpenRouter reviewer. The checkout is removed on every path.
5. Runs share a process-wide bound (`CMD_MAX_CONCURRENCY`, default 1), so a burst of webhooks
   queues instead of starting many agents.

The comment footer names the reviewer and model; for `cmd` it shows tokens
(`tokens 162.0k in / 6.5k out`) since the CLI reports no price.

| Variable | Meaning |
|---|---|
| `REVIEWER` | `openrouter` (default) or `cmd` |
| `CMD_PATH` | The `cmd` binary (default `cmd` on `PATH`) |
| `CMD_MODEL` | Model for `cmd --model`; unset uses the CLI's default |
| `CMD_MAX_TURNS` | Turn cap per review (default `25`); hitting it falls back |
| `CMD_TIMEOUT_SECONDS` | Wall-clock limit per review (default `300`); the process group is killed |
| `CMD_MAX_CONCURRENCY` | Concurrent `cmd` runs (default `1`) |
| `CMD_CHECKOUT_DIR` | Parent folder for temporary checkouts (default: the system temp dir) |
| `COMMAND_CODE_API_KEY` | How a headless server logs `cmd` in; passed through to `cmd` only |

Server setup: install Node.js, then `npm i -g command-code@latest`. On a machine with a
browser, `cmd login` once is enough. On a headless server, create an API key in Command Code
Studio and set `COMMAND_CODE_API_KEY`; `cmd status` should then report
`Source: $COMMAND_CODE_API_KEY`. The server also needs `git` 2.32 or newer. The Docker image
above does not include Node or `cmd`; add them to the image or run the app on the host.

## Static checks as evidence

With `STATIC_CHECKS=on`, a finding must be backed by evidence, and cheap linters supply some
of it. This is off by default.

- **Tools**: inside the `cmd` reviewer's checkout, Bug Sweeper also checks out the base commit
  and runs, on the files the pull request touches, each tool that is installed and relevant:
  `ruff check` for `.py` (with `--isolated --select E9,F`, so the PR's config is ignored),
  `terraform fmt -check` for `.tf`/`.tfvars` (no `init`, no providers, no network), and
  `shellcheck --norc` for `.sh`/`.bash`. Nothing from the pull request is executed. Each run
  has a timeout and a 1 MB output cap; symlinks and paths outside the checkout are skipped.
- **Only new issues**: an issue counts when it is on the head and not on the base (compared
  by tool, file, code, and message, since line numbers shift).
- **In the prompt and the comment**: the new issues go to the `cmd` agent as evidence and
  into a **Static checks** row of the comment's Verification table, with any tool that was
  missing, timed out, or failed.
- **Evidence rule**: every reviewer is told that a `P0`, `P1`, or `P2` finding must carry an
  `evidence` string: a line quoted from the code at its `file:line`, or a static-check result
  cited as `<tool> <code>`. After parsing, Bug Sweeper checks a citation against the new
  static issues, and a quote against the head file (within three lines of the cited line).
  With `cmd`, that is any file the answer cites, read from the checkout before it is removed,
  so a finding on a caller outside the diff can keep its priority. Without a checkout, the
  file's diff is used. A finding that fails is downgraded to `P3` with a note, and `P0`-`P2`
  labels with no finding left at that level are dropped. When a quote cannot be checked
  (no checkout and no patch for that file, or a file over 512 KB), the finding keeps its
  priority with an "evidence not verifiable" note.

The tools need the checkout, so they run only with `REVIEWER=cmd`; with `openrouter` the
comment says so and only the evidence rule applies. If `cmd` fails after the checks ran, the
fallback review still gets the rule and the comment still shows the row.

| Variable | Meaning |
|---|---|
| `STATIC_CHECKS` | `on` or `off` (default `off`) |
| `STATIC_CHECKS_TIMEOUT_SECONDS` | Wall-clock limit per tool run (default `60`) |

Server setup: install whichever tools you want on the app's `PATH`, for example
`pip install ruff`, `apt-get install shellcheck`, and the `terraform` binary from HashiCorp.
A tool that is missing is skipped and named in the comment.

## Configuration

| Variable | Meaning |
|---|---|
| `GITHUB_APP_ID` | The GitHub App id |
| `GITHUB_PRIVATE_KEY` | The App private key PEM (`\n` accepted) |
| `GITHUB_PRIVATE_KEY_BASE64` | Base64 of the PEM, if you prefer |
| `GITHUB_WEBHOOK_SECRET` | The webhook secret you set on the App |
| `CRABSWEEPER_MENTION` | Trigger handle (default `@crabsweeper`) |
| `PORT` | HTTP port (default `8000`) |
| `REVIEW_RULES_PATH` | Review rules: a `.md` file, or a folder of `*.md` joined in name order |

`REVIEW_RULES_PATH` unset, or pointing at a path that does not exist, runs the review
without extra rules and logs one line saying so. A path that exists but cannot be read
(permissions, not UTF-8, neither file nor folder) stops startup with an error naming the
variable. In Docker, mount the rules read-only and point the variable at the mount:
`-v /srv/bug-sweeper/rules:/rules:ro -e REVIEW_RULES_PATH=/rules`.

## Run locally

```bash
cp .env.example .env          # fill in GITHUB_*, SMEE_URL, and one provider
uv sync --dev
./scripts/dev.sh              # starts the smee relay and the app together
```

GitHub's **Webhook URL** must be public HTTPS, so set it to your smee channel
(`https://smee.io/<channel>`, the same value as `SMEE_URL`). When hosted, it is simply
`https://your-host/webhook`. See [docs/github-app.md](docs/github-app.md) for the exact App
fields: permissions, events, and SSL verification.

## Deploy anywhere

```bash
docker build -t crabsweeper .
docker run --env-file .env -p 8000:8000 crabsweeper
```

The same image runs on a VPS behind any reverse proxy, or as a Databricks App (point the app
command at `uvicorn --factory crabsweeper.app:create_app` and inject the same env).

## Development

```bash
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
uv run pyright
uv run vulture src --min-confidence 80
```
