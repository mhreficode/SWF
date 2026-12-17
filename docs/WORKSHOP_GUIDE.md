# Software Factory (SWF) Hands-On Workshop Guide

A practical **2–3 hour facilitator and participant training handbook** for running deterministic, milestone-gated software engineering workflows with SWF against the included `AccessHub` codebase.

---

## Workshop Agenda (2.5–3 Hours)

| Time | Module | Format | Lab / Reference |
| :--- | :--- | :--- | :--- |
| `0:00 – 0:15` | Setup & Environment Verification | Guided | `./bin/swf_copilot.sh --check` |
| `0:15 – 0:40` | Module 1: Playbooks & Preventing Context Rot | Concept + Demo | `PLAYBOOK.template.md`, `validate-playbook` |
| `0:40 – 1:15` | Module 2: Running `/swf` Happy Path on `AccessHub` | Live Lab | `exercises/01-happy-path.md` |
| `1:15 – 1:30` | Break | — | — |
| `1:30 – 2:00` | Module 3: Automated Failure Recovery & Fast Fixes | Live Lab | `exercises/02-test-failure-replan.md` |
| `2:00 – 2:25` | Module 4: Deterministic Guardrails & Role Confinement | Demo + Exercise | `swf-guards.json`, `swf_hook.py` |
| `2:25 – 2:55` | Module 5: Stage 4 Remote Copilot PR Review Loop | Live Lab | `exercises/03-copilot-pr-review-loop.md` |
| `2:55 – 3:00` | Q&A, Team Adoption & `install_swf.py` | Wrap-up | `scripts/install_swf.py --verify` |

---

## Prerequisites & 5-Minute Setup

### Required Environment
- **Operating System**: Linux, macOS, or Windows via **WSL2** or **Git Bash** (with `bash` and `python3` on `PATH`)
- **Python 3.10+** (standard library only for all SWF scripts; `pytest` in a local `.venv` if running the test suites)
- **Node.js 20+** (to execute real `AccessHub` Vitest unit tests offline during labs)
- **Git 2.30+**
- **GitHub Copilot CLI** (for live interactive `/swf` sessions) or **VS Code** with Copilot Chat enabled
- **`gh` CLI** (required only for optional `--live` GitHub PR runs; **not** needed for workshop `--dry-run` labs)

### 5-Minute Pre-Flight Check

Run these commands from the cloned SWF repository root:

```bash
# 1. Verify all SWF scripts, hooks, JSON configs, skill, template, and 6 custom agents
./bin/swf_copilot.sh --check

# 2. Optional — for the AccessHub labs, clone the workshop sample app into ./AccessHub
#    git clone https://github.com/mhreficode/AccessHub.git ./AccessHub
#    (cd ./AccessHub && npm install)
#    git -C ./AccessHub remote set-url --push origin DISABLED_NO_PUSH
if [ -d ./AccessHub/.git ]; then
  git -C ./AccessHub status --porcelain                 # expected: empty
  git -C ./AccessHub branch --show-current              # expected: main
  git -C ./AccessHub remote get-url --push origin       # expected: DISABLED_NO_PUSH
fi

# 3. Verify Node & Python versions
node -v && python3 --version
```

> **Facilitator Note**: For the hands-on `AccessHub` labs, have participants clone `https://github.com/mhreficode/AccessHub.git` into `./AccessHub` (gitignored by `.gitignore`), run `npm install` inside `./AccessHub`, and lock its push URL with `git -C ./AccessHub remote set-url --push origin DISABLED_NO_PUSH` (or target any TypeScript/Python repo of their choice with `--target-repo /path/to/repo`). All hands-on labs operate inside isolated clones under `.scratch/` (never `/tmp`), keeping `./AccessHub` clean on `main`.

---

## Module 1: How SWF Playbooks Prevent Context Rot

### Why Ad-Hoc Prompts Degrade
When a single agent session plans, edits 20 files, debugs failing tests, and writes PR descriptions in one unbounded conversation, earlier constraints drift out of context, test discipline weakens, and fixes create cascading regressions.

### How SWF Solves It
1. **Explicit Playbook Before Code (`Stage 1`)**:
   - `swf-planner` (`claude-opus-5.5`, high reasoning) inspects the repo **read-only** and writes `.swf/runs/<run-id>/PLAYBOOK.md` using `.github/skills/swf/templates/PLAYBOOK.template.md`.
   - Every milestone must define:
     - **Token Budget**: `100,000–150,000` target tokens, strictly `<= 200,000` (enforced by `swf_ctl.py validate-playbook`).
     - **Estimated Time**: `Build: Xm | Review & Test: Ym | Total: Zm` (total must fit `--target-minutes` when specified).
     - **Exact Build Plan**: concrete files, symbols, interfaces, and edge cases.
     - **Tests & Pass/Fail Criteria**: exact shell commands and objective exit-code/assertion gates.
2. **Cohesive Sizing (`2..8` Milestones)**:
   - Splitting by natural verification boundaries (e.g., *M1: Validator & Types* → *M2: Service/Matcher & Integration*) gives every milestone a 2-second test gate while keeping executor context lean.
3. **Artifact-First Handoffs**:
   - Full plans, diffs, review notes, and test logs live on disk under `<repo>/.swf/runs/<run-id>/milestones/m<N>/`. Subagents return concise `<= 12 KB` summaries so the orchestrator never drowns in raw tool output.

### Quick Demo Command

```bash
python3 scripts/swf_ctl.py validate-playbook \
  --standalone \
  --playbook .github/skills/swf/templates/PLAYBOOK.template.md \
  --json
```

---

## Module 2: Running `/swf` on a Real `AccessHub` Feature

### End-to-End Walkthrough
Start an interactive SWF session targeting `AccessHub` (or an isolated lab clone):

```bash
./bin/swf_copilot.sh --target-repo ./AccessHub
```

Then run:

```text
/swf Add service search filter validation and matching helper in AccessHub --time 35m --repo ./AccessHub
```

Watch the deterministic state machine advance through `swf_ctl.py next-action`:
1. `init` creates branch `swf/<slug>` and `.swf/runs/<run-id>/state.json` (`status: "planning"`).
2. `plan` dispatches `swf-planner` → writes `PLAYBOOK.md` → `validate-playbook` loads normalized `playbook.json`.
3. For each milestone `M_i`:
   - **`build`**: `swf-orchestrator` launches a fresh `swf-executor` (`claude-sonnet-5.5`, high reasoning) in `mode: "background"` so its `agent_id` remains warm for `M_i`, then records completion with `swf_ctl.py record-build --milestone <N> --executor-agent-id <id>`.
   - **`review`**: `swf-orchestrator` launches `swf-reviewer` (`claude-haiku-5.5`) in `mode: "background"`, which inspects `git diff` against `PLAYBOOK.md` and emits `VERDICT: PASS | REJECT` and `FIX_SIZE: small | large`.
   - **`test`**: `swf-orchestrator` launches `swf-tester` (`claude-haiku-5.5`) in `mode: "background"`, executes the exact Playbook test commands (e.g., Vitest), writes `test-report.md`, and emits `TEST_VERDICT: PASS | FAIL`.

### Warm-Executor Reuse & Warm-Reviewer/Tester Delta-Verification Rules

| Subagent | Lifecycle Scope | On Small Same-Milestone Fix | On Next Milestone (`M_{i+1}`) or `fix_size == "large"` |
| :--- | :--- | :--- | :--- |
| `swf-executor` | Launched in `mode: "background"` per milestone | Reused via `write_agent(agent_id=reuse_executor_agent_id)` — retains exact file context for rapid fixes | Brand-new `swf-executor` instance |
| `swf-reviewer` | Launched in `mode: "background"` per milestone | Reused via `write_agent` for **delta verification**: checks only the reported issue(s) + regression risk | Brand-new `swf-reviewer` instance |
| `swf-tester` | Launched in `mode: "background"` per milestone | Reused via `write_agent` for **delta + regression verification**: re-runs failing test(s) + milestone regression suite | Brand-new `swf-tester` instance |

> **Hands-On Lab**: Complete [`exercises/01-happy-path.md`](../exercises/01-happy-path.md) now (`~30 min`).

---

## Module 3: Observing Automated Failure Recovery

What happens when code passes review but fails real tests? SWF treats test failure as a **first-class control-plane transition**, never an ad-hoc retry loop.

### The Remediation Loop (`Stage 3`)
1. `swf-tester` runs the real test suite, sees a non-zero exit code, captures the failing assertion in `milestones/m<N>/test-report.md`, and records:
   ```bash
   python3 scripts/swf_ctl.py record-test --repo <repo> --milestone 2 --verdict FAIL --json
   ```
2. `swf_ctl.py` increments `fix_attempts` (halting cleanly with exit `2` / `action: "halt_escalate"` if `fix_attempts > max_fix_attempts`) and returns `next-action == "replan"` (`swf-planner`).
3. A fresh `swf-planner` inspects `PLAYBOOK.md`, `test-report.md`, and `git diff`, writes `milestones/m<N>/remediation-<attempt>.md`, optionally updates `PLAYBOOK.md` (re-validating preserves `fix_attempts` and `executor_agent_id`), and runs:
   ```bash
   python3 scripts/swf_ctl.py record-replan --repo <repo> --milestone 2 --fix-size small --json
   ```
4. Notice the two key defaults that eliminate wasted work:
   - **`fix_size: "small"`**: `next-action` returns `action: "fix_build"` with `reuse_executor_agent_id` pointing to the warm milestone `swf-executor`.
   - **`requires_review_after_fix: false`**: After the warm executor applies the targeted fix and runs `record-build`, `next-action` transitions **directly to `test` (`swf-tester`)**, skipping redundant re-review!
   - The warm `swf-tester` then performs **delta + regression verification** (re-running the failing test plus the milestone suite) and records `PASS`.
   - Only pass `--requires-review-after-fix` when a remediation changes architecture, public API contracts, or security boundaries.

> **Hands-On Lab**: Complete [`exercises/02-test-failure-replan.md`](../exercises/02-test-failure-replan.md) now (`~25 min`).

---

## Module 4: Deterministic Guardrails (`swf-guards.json` + `swf_hook.py`)

Prompt instructions alone are advisory; SWF pairs them with **deterministic, fail-closed hooks** in `.github/hooks/swf-guards.json` invoking `hooks/swf_hook.py` on every tool call.

### What `swf_hook.py` Enforces
1. **Role Write Confinement**:
   - `swf-planner`, `swf-reviewer`, and `swf-tester` are **denied** any `create`, `edit`, patch, or shell redirection targeting paths outside `<repo>/.swf/`.
   - Their `swf_ctl.py` CLI usage is also restricted by role (e.g., `swf-reviewer` can only invoke `status`, `next-action`, `record-review`).
   - Only `swf-executor` edits application source and tests.
2. **Workspace & `/tmp` Boundaries**:
   - Any path or shell command referencing `/tmp` or escaping `SWF_ALLOWED_ROOT` is denied fail-closed.
3. **Secret & Authorship Hygiene**:
   - Blocks private keys, GitHub/AWS/Slack/API tokens, and automated `Co-Authored-By:` trailers in file writes and git commits.
4. **Protected Branch & Premature Merge Gate**:
   - Blocks commits/pushes directly to `main`/`master` and blocks `gh pr merge` until `state.json` proves:
     - All milestones are `done`
     - `pr.copilot_approved == true`
     - `pr.unresolved_threads == 0`
     - `pr.ci_passed == true`
5. **Audit Trail & Session Banner**:
   - `postToolUse` (`--post`) appends sanitized JSONL entries to `.swf/logs/` (argument keys only, never secret values).
   - `sessionStart` (`--session-start`) prints a concise active-run banner.

### Live Demonstration Snippets

Test `swf-reviewer` write confinement directly against `hooks/swf_hook.py`:

```bash
# DENIED: swf-reviewer attempting to edit application source code
echo '{"cwd":"'"$PWD"'","agentType":"swf-reviewer","toolName":"edit","toolArgs":{"path":"apps/web/src/App.tsx","old_str":"a","new_str":"b"}}' \
  | SWF_ALLOWED_ROOT="$PWD" python3 hooks/swf_hook.py

# ALLOWED: swf-reviewer writing its review report inside .swf/
echo '{"cwd":"'"$PWD"'","agentType":"swf-reviewer","toolName":"create","toolArgs":{"path":".swf/runs/demo/milestones/m1/review-report.md","file_text":"VERDICT: PASS\nFIX_SIZE: small\n"}}' \
  | SWF_ALLOWED_ROOT="$PWD" python3 hooks/swf_hook.py
```

---

## Module 5: Stage 4 Remote GitHub Copilot PR Review Loop

When all milestones reach `done`, `state.json` moves to `awaiting_pr` and `swf-release` takes over via `scripts/swf_pr.py`.

### Workshop Sandbox (`--dry-run`, Default) vs Production (`--live`)

| Capability | Workshop Sandbox (`--dry-run`, default) | Production GitHub (`--live`) |
| :--- | :--- | :--- |
| Git Push & Merge Target | Local bare git repo (`<mock-dir>/remote.git` or local `origin`) | Real GitHub remote (requires `--allow-live-repo <owner/repo>`) |
| Remote Copilot Review | Simulated `copilot-pull-request-reviewer[bot]` (`--mock-scenario two_round\|clean\|custom`) | Real GitHub Copilot Code Review via `gh` REST & GraphQL APIs |
| Round 1 Actionable Thread | Exits `10` with `PRRT_mock_1` in `.swf/runs/<id>/pr/round-1.json` | Exits `10` with real unresolved Copilot thread IDs |
| SHA-Advance Check | `resolve-threads --reason fixed` requires a new commit (`HEAD` advanced) | Same — blocks resolving fixed threads without a new commit |
| Approval & Merge Gate | Verifies `approved_sha == head_sha`, `unresolved_threads == 0`, `ci_passed == true`, then merges into bare remote `main` | Verifies same gates + `--match-head-commit <approved_sha>`, then runs `gh pr merge` |

> **Remote Copilot `COMMENTED` Nuance**: GitHub Copilot Code Review often submits review state `COMMENTED` even on a clean PR. `swf_pr.py` treats `COMMENTED` on the current `head_sha` as approved **only** when `unresolved_threads == 0` and the review body has no blocking markers.

> **Hands-On Lab**: Complete [`exercises/03-copilot-pr-review-loop.md`](../exercises/03-copilot-pr-review-loop.md) now (`~25 min`).

---

## Adopting SWF in Your Team Repository

After the workshop, install SWF into any existing repository without overwriting your team's existing skills, agents, or workflows:

```bash
python3 scripts/install_swf.py \
  --target /path/to/team-repo \
  --verify
```

---

## Troubleshooting & FAQ

| Symptom | Cause | Fix |
| :--- | :--- | :--- |
| `validate-playbook` fails with `token_budget exceeds 200000` | Milestone scope is too broad | Split the milestone into two cohesive milestones (`100K–150K` tokens each) and re-run `validate-playbook` |
| `validate-playbook` fails with milestone count outside `2..8` | Too few or too many milestones | Combine trivial steps or pass `--allow-large` for legitimate 9–20 milestone builds |
| `swf_hook.py` denies a tool call with `role confinement` | `swf-planner`, `swf-reviewer`, or `swf-tester` attempted to write outside `.swf/` | Route source/test edits to `swf-executor`; keep review/test artifacts under `.swf/runs/<run-id>/` |
| `swf_hook.py` denies a command referencing `/tmp` | Workspace hygiene invariant forbids `/tmp` | Use `<repo>/.swf/` or `.scratch/` for temporary files |
| `swf_pr.py resolve-threads` exits `2` (`HEAD has not advanced`) | Fix was edited but not committed | Run tests, `git add` + `git commit` the fix, push, then re-run `resolve-threads` |
| `swf_pr.py merge` or `record-pr --merged` exits `2` | One or more merge gates unmet (`copilot_approved`, `unresolved_threads`, `ci_passed`, or `head_sha != approved_sha`) | Inspect `unmet_gates` in the JSON output and complete the missing review/CI/SHA step |
| Vitest cannot find packages inside a `.scratch/` clone | `AccessHub` dependencies are not installed inside the fresh clone | Symlink `node_modules` from `./AccessHub/node_modules` (after running `npm install` in `./AccessHub`) and add `node_modules` to `.git/info/exclude`, or run `npm ci` inside the clone |
| `./bin/swf_copilot.sh --check` fails | Missing file, invalid JSON, or Python syntax error | Read the exact error line printed by `--check` and run `python3 -m pytest tests -v` |
