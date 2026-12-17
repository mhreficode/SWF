---
name: swf
description: "End-to-end Software Factory (SWF) lifecycle: turns a GitHub Issue or Feature Request into a validated milestone Playbook, executes Build -> Review -> Test per milestone with automated failure re-planning, opens the PR, waits for Remote GitHub Copilot review, fixes review findings, and merges."
argument-hint: "<issue-number, URL, or feature description> [--time 45m] [--repo ./AccessHub] [--live]"
---

# SWF — End-to-End Software Factory Lifecycle

Execute the deterministic Software Factory workflow from issue/feature prompt to merged PR.
Drive every state transition through `scripts/swf_ctl.py` and every Stage 4 PR/review/merge step through `scripts/swf_pr.py`.

## Core Invariants
- **Workspace & Scratch Discipline**: Keep all run artifacts under `<target-repo>/.swf/runs/<run-id>/`. Never read or write `/tmp`.
- **Inline Return Ceiling**: Subagents write detailed plans, diffs, and logs to `.swf/runs/<run-id>/` and return concise summaries (`<= 12 KB`).
- **Deterministic Control Plane**: Never skip phases manually, never override a `swf-tester` `FAIL` verdict with `PASS`, and never mix `--dry-run` and `--live` `swf_pr.py` calls on the same run. Always query `scripts/swf_ctl.py next-action --repo <target-repo> --json` to select the next transition.
- **Same-Executor Fast Fix Rule**:
  - Start each milestone `M_i` with a fresh `swf-executor` launched in `mode: "background"` so its `agent_id` stays warm for `M_i`. Record its ID via `swf_ctl.py record-build --executor-agent-id <agent_id>`.
  - When a review `REJECT` or test-failure remediation has `fix_size == "small"` (default), `next-action` emits `reuse_executor_agent_id`. Send the targeted fix to **that same milestone `swf-executor` via `write_agent`** instead of cold-starting a new executor.
  - Spawn a brand-new `swf-executor` ONLY when advancing to the **next milestone** OR when `fix_size == "large"`.
- **Warm-Reviewer & Tester Delta Rule**:
  - Launch each milestone's `swf-reviewer` and `swf-tester` in `mode: "background"` as well so after a milestone fix, follow-up verification returns to **the same milestone `swf-reviewer` / `swf-tester` via `write_agent`** scoped strictly to verifying the reported issue plus regression checks.
  - Launch fresh `swf-reviewer` and `swf-tester` instances only when advancing to the next milestone.

---

## Step 0 — Parse Input & Initialize Run

1. Parse `$ARGUMENTS`:
   - **Issue / Feature Request**: GitHub issue number (`#42`), URL, or natural-language feature description.
   - **Optional Timeline (`--time <N>m`)**: Convert to integer minutes (`--target-minutes`). If omitted, omit `--target-minutes` so `swf-planner` proposes a fast, high-quality realistic timeline.
   - **Target Repository (`--repo <path>`)**: If explicitly provided, use it. Otherwise, if invoked from the SWF bundle root and `./AccessHub` exists (and the prompt targets AccessHub), use `./AccessHub`; otherwise use `.` (current repository root).
   - **PR Mode**: Default to `--dry-run` (safe local bare-git + simulated Remote Copilot review). Only pass `--live --allow-live-repo <owner/repo>` when the user explicitly requests `--live` and confirms the target repository.
2. Initialize the run and feature branch:
   ```bash
   python3 scripts/swf_ctl.py init \
     --repo <target-repo> \
     --issue "<issue-or-feature>" \
     [--target-minutes <minutes>] \
     --create-branch \
     --json
   ```
   Capture `run_id` and `branch` from the JSON output.

---

## Step 1 — Planning (`swf-planner`)

1. Confirm `next-action` returns `action: "plan"`, `agent: "swf-planner"`.
2. Dispatch a fresh `swf-planner` subagent (`model: claude-opus-5.5`, `reasoning-effort: high`, fallback `gemini-4-carbon`) with:
   - The issue/feature details, target repository path, `run_id`, and optional `target_minutes`.
   - Instruction to inspect the repository read-only and write `.swf/runs/<run_id>/PLAYBOOK.md` following `.github/skills/swf/templates/PLAYBOOK.template.md`.
   - Every milestone MUST include:
     1. **Exact Build Plan** for `swf-executor` (concrete files, interfaces, behavior, and edge cases).
     2. **Tests & Pass/Fail Criteria** (exact test commands and verifiable pass/fail assertions).
     3. **Estimated Time** (`Build: Xm | Review & Test: Ym | Total: Zm`) respecting user timeline (or proposing a fast, realistic, high-quality schedule).
     4. **Token Budget** (`<= 150,000` target, hard ceiling `<= 200,000`), decomposed into cohesive milestones (neither trivial micro-tasks nor unwieldy monoliths).
3. Validate and load the Playbook:
   ```bash
   python3 scripts/swf_ctl.py validate-playbook \
     --repo <target-repo> \
     --playbook <target-repo>/.swf/runs/<run_id>/PLAYBOOK.md \
     --json
   ```
   If validation fails (`exit 1`), send the exact validation errors back to `swf-planner` to correct `PLAYBOOK.md` and re-validate before proceeding.

---

## Step 2 — Per-Milestone Execution Loop (`swf_ctl.py next-action`)

Repeat while `next-action` returns a milestone action (`build`, `review`, `test`, `replan`, `fix_build`):

1. **Build (`action: "build"` or `"fix_build"`)**:
   - Check `reuse_executor_agent_id` in `next-action` output:
     - If `reuse_executor_agent_id` is non-null (`fix_size == "small"` on the current milestone): send the focused fix instructions via `write_agent(agent_id=reuse_executor_agent_id, message=...)`.
     - Otherwise (first build of `M_i`, or `fix_size == "large"`): launch a **fresh `swf-executor`** (`claude-sonnet-5.5`, `reasoning-effort: high`) with `mode: "background"` so its `agent_id` remains warm for `M_i`.
   - Instruct `swf-executor` to implement `M_i` (or the remediation fix), run quick local sanity checks, commit clean milestone changes if appropriate, and write `.swf/runs/<run_id>/milestones/m<N>/build-summary.md`.
   - Record build completion:
     ```bash
     python3 scripts/swf_ctl.py record-build \
       --repo <target-repo> \
       --milestone <N> \
       --executor-agent-id <agent_id> \
       --summary-file <target-repo>/.swf/runs/<run_id>/milestones/m<N>/build-summary.md \
       --json
     ```

2. **Review (`action: "review"`)**:
   - Dispatch a **fresh `swf-reviewer`** (`claude-haiku-5.5`) to inspect the milestone diff against `PLAYBOOK.md` and write `.swf/runs/<run_id>/milestones/m<N>/review-report.md` ending with `VERDICT: PASS | REJECT` and `FIX_SIZE: small | large`.
   - Record the review verdict:
     ```bash
     python3 scripts/swf_ctl.py record-review \
       --repo <target-repo> \
       --milestone <N> \
       --verdict <PASS|REJECT> \
       --fix-size <small|large> \
       --report-file <target-repo>/.swf/runs/<run_id>/milestones/m<N>/review-report.md \
       --json
     ```
   - On `REJECT`: `next-action` returns `action: "build"` with `reuse_executor_agent_id` set if `fix_size == "small"`, or `null` if `fix_size == "large"`. Route the fix accordingly, then re-review.

3. **Test (`action: "test"`)**:
   - Dispatch a **fresh `swf-tester`** (`claude-haiku-5.5`) to run every Playbook post-milestone test command plus edge-case checks, writing `.swf/runs/<run_id>/milestones/m<N>/test-report.md` ending with `TEST_VERDICT: PASS | FAIL`.
   - Record the test verdict:
     ```bash
     python3 scripts/swf_ctl.py record-test \
       --repo <target-repo> \
       --milestone <N> \
       --verdict <PASS|FAIL> \
       --report-file <target-repo>/.swf/runs/<run_id>/milestones/m<N>/test-report.md \
       --json
     ```
   - On `PASS`: `swf_ctl.py` marks `M_i` `done` and advances to `M_{i+1}` (where a fresh `swf-executor` will be launched) or `awaiting_pr` when all milestones complete.

---

## Step 3 — Automated Failure Remediation Loop (`action: "replan"`)

When `swf-tester` returns `FAIL` on `M_i` (within `max_fix_attempts`):

1. Dispatch a **new `swf-planner`** subagent in **Failure Remediation Mode** with `PLAYBOOK.md`, `test-report.md`, and the current diff.
2. `swf-planner` inspects the failure, writes `.swf/runs/<run_id>/milestones/m<N>/remediation-<attempt>.md` (and updates `PLAYBOOK.md` if milestone details changed), and specifies:
   - `requires_review_after_fix`: `false` by default (re-testing alone is sufficient after targeted fixes unless architectural or security boundaries changed).
   - `fix_size`: `small` (default — reuses the warm milestone `swf-executor` via `write_agent`) or `large` (spawns a fresh `swf-executor`).
3. Record remediation:
   ```bash
   python3 scripts/swf_ctl.py record-replan \
     --repo <target-repo> \
     --milestone <N> \
     --plan-file <target-repo>/.swf/runs/<run_id>/milestones/m<N>/remediation-<attempt>.md \
     --fix-size <small|large> \
     [--requires-review-after-fix | --no-requires-review-after-fix] \
     --json
   ```
4. Execute `fix_build` -> optional `review` (ONLY if `requires_review_after_fix == true`) -> fresh `swf-tester`.
5. If `next-action` returns `action: "halt_escalate"` (`exit 2`, `max_fix_attempts` exceeded), stop cleanly and present the remediation history to the operator.

---

## Step 4 — Push, PR, Remote GitHub Copilot Review & Merge (`action: "pr_push_review_merge"`)

When all milestones are `done`:

1. Ensure all milestone changes are committed on the feature branch (`git status --porcelain` clean).
2. Dispatch `swf-release` (or run `scripts/swf_pr.py gate-cycle` directly) to push the branch, create the PR, request Remote GitHub Copilot review (`copilot-pull-request-reviewer[bot]`), and poll review/CI status:
   - Safe dry-run (default):
     ```bash
     python3 scripts/swf_pr.py gate-cycle \
       --repo <target-repo> \
       --dry-run \
       --mock-dir <target-repo>/.swf/runs/<run_id>/pr/mock
     ```
   - Live GitHub PR + Remote Copilot review (only when explicitly requested):
     ```bash
     python3 scripts/swf_pr.py gate-cycle \
       --repo <target-repo> \
       --live \
       --allow-live-repo <owner/repo>
     ```
3. Handle the exit code:
   - **Exit `0`**: Remote Copilot approved with `0` unresolved threads, CI passed, and PR merged! Verify `swf_ctl.py status --json` shows `status: "merged"` and present the concise final summary.
   - **Exit `10` (`ACTIONABLE_REVIEW_COMMENTS`)**:
     1. Read `<round_file>` (`.swf/runs/<run_id>/pr/round-<n>.json`) to inspect `actionable_threads`.
     2. Route the fix to `swf-executor` (reuse warm executor via `write_agent` if small/available, else launch fresh `swf-executor`).
     3. Verify with a fresh `swf-tester`, then commit the fix so HEAD SHA advances.
     4. Push the new commit (`swf_pr.py push ...`) and resolve the addressed thread IDs:
        ```bash
        python3 scripts/swf_pr.py resolve-threads \
          --repo <target-repo> \
          --thread-ids <id1,id2> \
          [--dry-run --mock-dir <dir> | --live --allow-live-repo <owner/repo>]
        ```
     5. Re-run `scripts/swf_pr.py gate-cycle ...` until Remote Copilot approves (`exit 0`) and merges!
   - **Exit `2` (`GATE_REFUSED`)**: Inspect `unmet_gates` in the JSON output and resolve the missing gate before retrying.

See `references/lifecycle-protocol.md` for the full state machine, exit codes, and token-sizing heuristics.
