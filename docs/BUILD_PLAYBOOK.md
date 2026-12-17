# SWF Build Playbook

## Global Invariants & Runtime Contract
- **Target Bundle Root**: The SWF repository root (usable directly targeting `./AccessHub` or any external repo via `--target-repo`/`--repo`, and installable into any repository via `scripts/install_swf.py` or `plugin.json`).
- **Python Execution**: CLI and hook scripts (`swf_ctl.py`, `swf_hook.py`, `swf_pr.py`, `install_swf.py`) use Python 3 standard library only so `python3` runs with zero external runtime dependencies.
- **Inline Return Ceiling**: Every SWF subagent writes full reports, diffs, and logs under `<repo>/.swf/runs/<run-id>/` and returns `<= 12 KB` inline text; `/tmp` is never read or written.
- **Fresh Subagent Isolation**: Orchestrator dispatches a fresh subagent invocation per lifecycle transition returned by `swf_ctl.py next-action`.

## Overall Time & Token Budget Summary

| Milestone | Deliverable Scope | Build + Test Time | Executor Token Budget | Verification Gate |
| :--- | :--- | :--- | :--- | :--- |
| **Milestone 1** | Control Plane, Playbook Validator & State Machine | `22 min` (`15m` build + `7m` test) | `125,000` (`<= 150K`) | `pytest tests/test_swf_ctl.py` |
| **Milestone 2** | Deterministic Hooks, Guardrails & Role Confinement | `20 min` (`13m` build + `7m` test) | `115,000` (`<= 150K`) | `pytest tests/test_swf_hooks.py` |
| **Milestone 3** | Stage 4 Copilot PR Engine, Skill, Agents & Installer | `28 min` (`20m` build + `8m` test) | `145,000` (`<= 150K`) | `pytest tests/test_swf_pr.py tests/test_swf_bundle.py` |
| **Milestone 4** | Workshop Training Kit & `AccessHub` E2E Verification | `25 min` (`15m` build + `10m` test) | `130,000` (`<= 150K`) | `pytest tests/test_e2e_accesshub.py` + full suite |
| **Total** | **4 Balanced Milestones (SWF Bundle)** | **`95 min`** | **`515,000` (`<= 150K`/ea)** | **All 5 pytest suites green + clean `AccessHub`** |

---

## Milestone 1: SWF Control Plane, Playbook Validator & Lifecycle State Machine

### Token Budget
- `125,000` tokens (`<= 150,000` milestone target; validator enforces `<= 200,000` ceiling).

### Estimated Time
- `Build: 15m | Review & Test: 7m | Total: 22m`

### Exact Build Plan
- Create `scripts/swf_ctl.py` and `tests/test_swf_ctl.py`.
- Persist run state at `<repo>/.swf/current_run` and `<repo>/.swf/runs/<run-id>/state.json` (plus `<swf-root>/.swf/current_target.json` pointer when invoked from the factory folder targeting a child repository such as `./AccessHub`) using atomic write-replace.
- Implement subcommands (`--repo <path>`, `--run-id <id>`, `--json`):
  - `init --issue <ref> [--target-minutes <int>] [--max-fix-attempts <int>] [--branch <name>]`
  - `validate-playbook --playbook <md-or-json> [--target-minutes <int>] [--allow-large]` (enforces `2..8` milestones unless `--allow-large`, non-empty `Exact Build Plan`, non-empty `Tests & Pass/Fail Criteria`, positive `Estimated Time` minutes fitting `target_minutes`, and `Token Budget <= 200000`; writes normalized `playbook.json` into the run directory)
  - `next-action` (deterministic transition engine: `plan` -> per milestone `build` [`swf-executor`] -> `review` [`swf-reviewer`] -> `test` [`swf-tester`]; on review `REJECT`: `build -> review -> test`; on test `FAIL`: `replan` [`swf-planner`] -> `fix_build` [`swf-executor`] -> `review` ONLY if `requires_review_after_fix == true` else `test` [`swf-tester`], bounded by `max_fix_attempts`; after all milestones `done`: `pr_push_review_merge` [`swf-release`] -> `complete`)
  - `record-build`, `record-review`, `record-test`, `record-replan`, `record-pr`, `status`.

### Tests & Pass/Fail Criteria
- Command: `python3 -m pytest tests/test_swf_ctl.py -v`
- Pass/Fail Criteria: Exit `0` with `>= 18` unit tests covering `init`, Markdown and JSON `validate-playbook` (including validating `docs/BUILD_PLAYBOOK.md` itself, invalid milestone counts, missing sections, `> 200000` token rejection, timeline overflow, `--allow-large`), happy path `build -> review -> test`, review `REJECT` loop, test `FAIL` default skip-review path (`replan -> fix_build -> test`), opt-in `--requires-review-after-fix` path, `max_fix_attempts` halt, and `pr_push_review_merge` merge-gate rules.

---

## Milestone 2: Deterministic Hooks, Guardrails & Subagent Role Confinement

### Token Budget
- `115,000` tokens (`<= 150,000`).

### Estimated Time
- `Build: 13m | Review & Test: 7m | Total: 20m`

### Exact Build Plan
- Create `.github/hooks/swf-guards.json`, `hooks/swf_hook.py`, and `tests/test_swf_hooks.py`.
- Wire `preToolUse`, `postToolUse` (`--post`), and `sessionStart` (`--session-start`) via `python3 "$COPILOT_HOOK_DIR/../../hooks/swf_hook.py"`.
- Implement fail-closed `toolArgs` decoding (`dict` or JSON string; always exit `0` on `preToolUse` with JSON `permissionDecision: "deny"` on violation), workspace and `/tmp` boundary enforcement, secret and authorship-footprint scans, dangerous command blocks, `agentType` role write confinement (`swf-planner`, `swf-reviewer`, `swf-tester` restricted to `.swf/`), protected-branch (`main`/`master`) and unverified `gh pr merge` blocks against `state.json`, `postToolUse` JSONL audit logging, and `sessionStart` active-run status banner.

### Tests & Pass/Fail Criteria
- Command: `python3 -m pytest tests/test_swf_hooks.py -v`
- Pass/Fail Criteria: Exit `0` with `>= 20` tests verifying `COPILOT_HOOK_DIR` invocation, fail-closed `toolArgs` handling, `/tmp` & outside-workspace path blocks, secret/identity blocks, dangerous command blocks, `agentType` `.swf/` write confinement vs `swf-executor` source writes, protected-branch & unapproved `gh pr merge` blocks, JSONL audit logs, and `--session-start` banner.

---

## Milestone 3: Stage 4 Remote Copilot PR Review/Merge Engine, SWF Skill, Subagents, Launcher & Installer

### Token Budget
- `145,000` tokens (`<= 150,000`).

### Estimated Time
- `Build: 20m | Review & Test: 8m | Total: 28m`

### Exact Build Plan
- Create `scripts/swf_pr.py` (`--live` using `git push -u`, `gh pr create`, requesting `copilot-pull-request-reviewer[bot]`, polling reviews + GraphQL `reviewThreads`, thread resolution, CI check verification, `gh pr merge`; plus `--dry-run --mock-dir` bare-git 2-round simulated Remote Copilot review -> fix -> approval -> merge).
- Create `.github/skills/swf/SKILL.md`, `templates/PLAYBOOK.template.md`, and `references/lifecycle-protocol.md`.
- Create `.github/agents/swf-{orchestrator,planner,executor,reviewer,tester,release}.agent.md` with verified Copilot CLI `1.0.122` frontmatter (`tools`, `model`, `reasoning-effort`).
- Create `.github/copilot-instructions.md`, `AGENTS.md`, `.github/copilot/settings.json`, `.vscode/settings.json`, `.copilot/mcp-config.json`, `plugin.json`, `bin/swf_copilot.sh`, `scripts/install_swf.py`, and tests `tests/test_swf_pr.py` + `tests/test_swf_bundle.py`.

### Tests & Pass/Fail Criteria
- Command: `python3 -m pytest tests/test_swf_pr.py tests/test_swf_bundle.py -v`
- Pass/Fail Criteria: Exit `0`; verifies 2-round `--mock-dir` bare-git PR cycle, mocked `--live` REST/GraphQL payloads, `.agent.md` frontmatter and tool/model validity, `PLAYBOOK.template.md` validation via `swf_ctl.py`, config JSON schemas, `swf_copilot.sh --check`, and `install_swf.py --verify`.

---

## Milestone 4: Workshop Training Kit & End-to-End Lifecycle Verification on `AccessHub`

### Token Budget
- `130,000` tokens (`<= 150,000`).

### Estimated Time
- `Build: 15m | Review & Test: 10m | Total: 25m`

### Exact Build Plan
- Create `README.md`, `docs/WORKSHOP_GUIDE.md`, and `exercises/{01-happy-path.md,02-test-failure-replan.md,03-copilot-pr-review-loop.md}`.
- Create `tests/test_e2e_accesshub.py` exercising an isolated git worktree + bare git remote of `./AccessHub` under `.scratch/`: installs SWF via `install_swf.py`, runs Milestone 1 happy path with real `AccessHub` Vitest execution + hook role-confinement verification, runs Milestone 2 test failure -> Planner remediation (`requires_review_after_fix: false`) -> skip-review fix -> Vitest pass, runs Stage 4 2-round simulated Remote Copilot PR review -> fix -> approval -> bare-remote merge, cleans temporary worktrees, and verifies `./AccessHub` is untouched.

### Tests & Pass/Fail Criteria
- Commands:
  - `python3 -m pytest tests -v`
  - `git -C ./AccessHub status --porcelain` (empty) and `git -C ./AccessHub remote get-url --push origin` (`DISABLED_NO_PUSH`).
- Pass/Fail Criteria: Exit `0` across all 5 test suites, zero `/tmp` usage, and clean `AccessHub` checkout.
