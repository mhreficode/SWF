# Software Factory (SWF) — Repository Instructions

For the full onboarding, architecture, role matrix, and operating handbook, read **[AGENTS.md](../AGENTS.md)** and **[PROJECT_KNOWLEDGE.md](../PROJECT_KNOWLEDGE.md)**.

## 1. Immediate Session Catch-Up
Whenever you start a session in this repository, run these quick read-only checks first:
1. `./bin/swf_copilot.sh --check` — confirms scripts, hooks, skill, template, and all 6 custom agents are healthy.
2. `python3 scripts/swf_ctl.py status --json` — checks whether an SWF run is currently active (`planning`, `in_progress`, `awaiting_pr`, `merged`, or `halted`). If active, run `python3 scripts/swf_ctl.py next-action --json` to resume from the exact next step.
3. If an optional `./AccessHub` workshop checkout is present: `git -C ./AccessHub status --short && git -C ./AccessHub remote -v` — verifies the testbed state and push lock (`DISABLED_NO_PUSH`).

## 2. How to Work With SWF
- **Run end-to-end (`/swf`)**: `/swf "<issue-or-feature>" [--time 45m] [--repo /path/to/repo]` (defaults to safe `--dry-run` PR simulation; pass `--live --allow-live-repo <owner/repo>` only when explicitly pushing/merging on GitHub, and never mix `--dry-run` and `--live` on the same run).
- **Install into another repo**: `python3 scripts/install_swf.py --target <repo> --verify` (preserves existing `.github/` files).
- **Validate SWF edits**: `python3 -m pytest tests -v` and `./bin/swf_copilot.sh --check`.

## 3. Core Lifecycle & Collaboration Rules
1. **Control Plane First**: Drive every state transition via `scripts/swf_ctl.py` (`init`, `validate-playbook`, `next-action`, `record-build`, `record-review`, `record-test`, `record-replan`, `record-pr`, `status`). Never hand-edit `state.json` and never override a `swf-tester` `FAIL` verdict with `PASS`.
2. **Coordinator & Five Specialist Roles** (tier/model configured in `.github/agents/swf-*.agent.md` frontmatter):
   - `swf-orchestrator`: Coordinates `/swf` transitions and subagent dispatch.
   - `swf-planner`: Writes `PLAYBOOK.md` (`150K–200K` max tokens/milestone, exact build plan, pass/fail tests, realistic time) and test-failure remediation plans (`requires_review_after_fix: false` by default). Confined to `.swf/`.
   - `swf-executor`: Implements milestones and fixes; runs local `lint`, `typecheck`, and `test` before completion. Never runs `git push` or `gh pr merge`.
   - `swf-reviewer` & `swf-tester`: Review diffs and execute Playbook test gates. Confined to `.swf/`.
   - `swf-release`: Runs `scripts/swf_pr.py` for push, PR creation, remote PR review request, thread resolution, and gated merge (`approved_sha == head_sha`, `0` unresolved threads, `ci_passed`).
3. **Warm Reuse Within Milestone, Fresh Across Milestones**: Launch each milestone's `swf-executor`, `swf-reviewer`, and `swf-tester` in `mode: "background"`. Route `fix_size == "small"` (`reuse_executor_agent_id`) and delta re-checks back to the same warm milestone agents via `write_agent`; spawn fresh agents on the next milestone or when `fix_size == "large"`.
4. **Hard Guardrails (`hooks/swf_hook.py`)**: Never touch `/tmp`, keep subagent replies `<= 12 KB` (store full artifacts under `.swf/runs/<run-id>/`), never commit/push directly to `main`/`master`, never expose secrets, and never add `Co-Authored-By` or automated authorship trailers.

