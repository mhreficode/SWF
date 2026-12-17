# AGENTS.md — Software Factory (SWF) Catch-Up & Operating Guide

Read this file first whenever you open a session in this SWF repository or work inside a repository where SWF is installed.

---

## 1. Fast Catch-Up Protocol (Run First)

Before making edits or starting a workflow, run these read-only checks to see what exists and whether a run is already in progress:

```bash
# 1. Verify bundle health (scripts, hooks, skill, template, 6 custom agents)
./bin/swf_copilot.sh --check

# 2. Check if an active or unfinished SWF run exists
python3 scripts/swf_ctl.py status --json 2>/dev/null || echo "No active SWF run"

# 3. If status shows an active run (status != "merged"), check the exact next transition
python3 scripts/swf_ctl.py next-action --json 2>/dev/null || true

# 4. If using an optional local ./AccessHub workshop testbed, inspect its state & remote push lock
if [ -d ./AccessHub/.git ]; then
  git -C ./AccessHub status --short
  git -C ./AccessHub branch --show-current
  git -C ./AccessHub remote -v
fi
```

For architectural background and verification notes, read [PROJECT_KNOWLEDGE.md](./PROJECT_KNOWLEDGE.md).

---

## 2. How SWF Works (End-to-End Lifecycle)

SWF turns an **Issue (`#N`, URL, or text)** or **Feature Request** into a merged Pull Request through a deterministic control plane (`scripts/swf_ctl.py`) and PR/review engine (`scripts/swf_pr.py`):

```text
User Prompt (/swf ...)
  -> [Init]      swf_ctl.py init --create-branch   (branch swf/<slug>, state.json)
  -> [Stage 1]   swf-planner                       (writes PLAYBOOK.md -> validate-playbook)
  -> [Stage 2]   Per-Milestone Loop (M_1 .. M_k):
                   swf-executor (build) -> swf-reviewer (PASS|REJECT) -> swf-tester (PASS|FAIL)
  -> [Stage 3]   On Test FAIL:
                   swf-planner (replan; requires_review_after_fix=false by default)
                   -> swf-executor (fix_build) -> [optional swf-reviewer] -> swf-tester
  -> [Stage 4]   All Milestones Done -> swf-release (swf_pr.py gate-cycle):
                   Push -> Open PR -> Request Remote Review (@copilot)
                   -> Poll Review + CI -> Fix Actionable Threads (exit 10) -> Gated Merge (exit 0)
```

### Key Design Rules
1. **Control Plane First**: Never hand-edit `.swf/runs/<run-id>/state.json`. Every transition goes through `scripts/swf_ctl.py` (`init`, `validate-playbook`, `next-action`, `record-build`, `record-review`, `record-test`, `record-replan`, `record-pr`, `status`).
2. **Playbook Sizing (`150K–200K` max tokens/milestone)**:
   - Every milestone in `PLAYBOOK.md` must define: `Token Budget` (`<= 200,000` ceiling, `100K–150K` target), `Estimated Time` (`Build + Review & Test` fitting `--target-minutes` if given, or a fast high-quality timeline if omitted), `Exact Build Plan`, and `Tests & Pass/Fail Criteria`.
   - Keep milestones cohesive (`2..8` by default, `--allow-large` for `1..20`) — neither trivial micro-steps nor huge monoliths.
3. **Warm Subagent Reuse Within a Milestone, Fresh Subagents Across Milestones**:
   - At the start of milestone `M_i`, launch `swf-executor`, `swf-reviewer`, and `swf-tester` in `mode: "background"`, and pass `--executor-agent-id <agent_id>` to `swf_ctl.py record-build`.
   - **Small fix (`fix_size == "small"`, default)**: `next-action` returns `reuse_executor_agent_id`. Send the fix back to **that same warm `swf-executor` via `write_agent`**, then send delta verification back to **that same warm `swf-reviewer` / `swf-tester` via `write_agent`** scoped to the reported issue + regression checks.
   - **Next milestone (`M_{i+1}`) or `fix_size == "large"`**: dispatch fresh subagent instances so context never bloats across milestones.
4. **Failure Remediation (`action: "replan"`)**:
   - When `swf-tester` records `FAIL`, dispatch a fresh `swf-planner` to inspect `test-report.md` + `git diff`, write `remediation-<attempt>.md`, and call `record-replan`.
   - By default `requires_review_after_fix` is `false` (`fix_build` goes straight to `test`); set `--requires-review-after-fix` only if architecture or security boundaries changed.
   - Never override a `swf-tester` `FAIL` verdict by manually recording `PASS`.
5. **Stage 4 Merge Gate**:
   - `swf_pr.py` and `swf_ctl.py` refuse merge (`exit 2`) unless: all milestones are `done`, `copilot_approved == true`, `unresolved_threads == 0`, `ci_passed == true`, and `approved_sha == head_sha == current HEAD`.

---

## 3. Who to Work With (Agent Roles & Boundaries)

One coordinator and five specialist roles live in `.github/agents/swf-*.agent.md` (each role's model and reasoning tier are pinned in its frontmatter), and their boundaries are enforced deterministically at runtime by `hooks/swf_hook.py`:

| Agent | Tier (see `.agent.md` frontmatter) | Write Scope | Responsibility & Allowed `swf_ctl.py` Commands |
| :--- | :--- | :--- | :--- |
| **`swf-orchestrator`** | High-effort coordinator | `.swf/` state via CLI | Coordinates `/swf` end-to-end, dispatches subagents via `task` / `write_agent`, runs `init`, `next-action`, `record-*`, `status`. |
| **`swf-planner`** | Frontier high-effort planner | **`.swf/` only** | Inspects repo read-only, writes `PLAYBOOK.md` and `remediation-*.md`. Allowed CLI: `status`, `next-action`, `validate-playbook`, `record-replan`. |
| **`swf-executor`** | High-effort builder | Target repo + `.swf/` | Implements milestone build plans and PR/review fixes; runs local `lint`, `typecheck`, and `test`; writes `build-summary.md`. Never runs `git push` or `gh pr merge`. |
| **`swf-reviewer`** | Fast independent reviewer | **`.swf/` only** | Reviews milestone diff vs `PLAYBOOK.md`, writes `review-report.md` (`VERDICT: PASS \| REJECT`, `FIX_SIZE: small \| large`). Allowed CLI: `status`, `next-action`, `record-review`. |
| **`swf-tester`** | Fast independent tester | **`.swf/` only** | Runs Playbook test/lint/typecheck suites, writes `test-report.md` (`TEST_VERDICT: PASS \| FAIL`). Allowed CLI: `status`, `next-action`, `record-test`. |
| **`swf-release`** | Release & PR gatekeeper | `.swf/` + git push/PR | Runs `scripts/swf_pr.py` (`gate-cycle`, `push`, `open-pr`, `request-review`, `wait-review`, `resolve-threads`, `merge`). |

---

## 4. How to Work With SWF (Common Workflows)

### A. Run an Issue or Feature End-to-End (`/swf`)
1. **Start from the SWF repo root**:
   ```bash
   ./bin/swf_copilot.sh --target-repo /path/to/your-repo
   ```
   *(If `./AccessHub` exists as a local workshop checkout and no `.git` exists in the bundle root, omitting `--target-repo` automatically targets `./AccessHub`.)*
2. **Safe Dry-Run Mode (default — local bare-git remote + simulated remote PR review)**:
   ```text
   /swf "Implement expiring service access from specs/access-expiration" --time 45m
   ```
3. **Live GitHub PR + Remote Review + Auto-Merge**:
   Confirm `origin` push URL on the target repo, run with `--live --allow-live-repo <owner/repo>`, and re-lock afterward if using a shared workshop testbed:
   ```bash
   # Inside the session on a repository you own:
   # /swf "Fix bug #12 ..." --time 25m --repo /path/to/your-repo --live --allow-live-repo <owner>/<repo>
   ```
   *(Never run `--dry-run` and `--live` on the same `run_id`.)*

### B. Resume an Interrupted Run
```bash
python3 scripts/swf_ctl.py status --repo /path/to/your-repo
python3 scripts/swf_ctl.py next-action --repo /path/to/your-repo --json
```
Read `<repo>/.swf/runs/<run-id>/PLAYBOOK.md` and dispatch the exact `agent` and `action` returned by `next-action`.

### C. Install SWF Into Another Team Repository
```bash
# Copy skill, 6 agents, hooks, and scripts into a repo (preserves existing .github/ files)
python3 scripts/install_swf.py --target /path/to/repo --verify
```

### D. Modify or Test SWF Itself
Whenever you edit `scripts/`, `hooks/`, `.github/`, `docs/`, or `exercises/`, validate before finishing:
```bash
python3 -m pytest tests -v
./bin/swf_copilot.sh --check
```

---

## 5. Deterministic Hook & Safety Guardrails (`hooks/swf_hook.py`)

`.github/hooks/swf-guards.json` runs `hooks/swf_hook.py` on `preToolUse`, `postToolUse`, and `sessionStart`:
- **No `/tmp` access**: Never read or write `/tmp` or `/var/tmp`. Store run artifacts in `<repo>/.swf/` and temporary test fixtures in `.scratch/`.
- **Inline output ceiling (`<= 12 KB`)**: Subagents write detailed reports to `.swf/runs/<run-id>/` and keep final chat responses under `12 KB` so outputs never spill to `/tmp`.
- **Restricted-role shell allowlist**: `swf-planner`, `swf-reviewer`, and `swf-tester` can run read-only `git`/`gh` queries, `cd <workspace-dir>`, `TZ=<IANA-Zone>` (validated via `zoneinfo`), `pytest`, `npm test` / `npm run {test*,lint,typecheck,check,workshop:validate}` (with optional `--prefix` or `--workspace`), `npx {vitest,tsc --noEmit,eslint}`, and role-scoped `swf_ctl.py` subcommands. Arbitrary scripts, inline `-c`/`-e` interpreters, and writes outside `.swf/` are denied.
- **Protected branches & secrets**: Direct commits/pushes to `main`/`master`, force-pushes, secrets/tokens in file content, and automated `Co-Authored-By` / authorship trailers are blocked.
- **`AccessHub` push lock**: Keep `git -C ./AccessHub remote get-url --push origin` set to `DISABLED_NO_PUSH` except during an explicitly approved `--live` run.

---

## 6. Key File Map

- `.github/skills/swf/SKILL.md` — `/swf` slash command & end-to-end orchestration procedure
- `.github/skills/swf/templates/PLAYBOOK.template.md` — Validated Playbook template
- `.github/skills/swf/references/lifecycle-protocol.md` — State machine, exit codes (`0`, `1`, `2`, `10`), token heuristics
- `.github/agents/swf-*.agent.md` — One coordinator and five specialist custom agents
- `.github/hooks/swf-guards.json` & `hooks/swf_hook.py` — Fail-closed runtime guardrails & JSONL audit logger
- `scripts/swf_ctl.py` — Playbook validator & lifecycle state machine CLI
- `scripts/swf_pr.py` — Stage 4 Push, PR, remote review, thread resolution & merge CLI
- `scripts/install_swf.py` — Non-destructive installer for external repositories
- `bin/swf_copilot.sh` — Safe CLI launcher (`--check`, `--target-repo`)
- `docs/WORKSHOP_GUIDE.md` & `exercises/01..03-*.md` — Facilitator guide & hands-on workshop labs
- `PROJECT_KNOWLEDGE.md` — Architecture reference & verification notes
- `AccessHub/` *(optional, gitignored)* — Local workshop sample app checkout for hands-on labs & E2E tests

