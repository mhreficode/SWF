# SWF Project Knowledge

## Purpose
This repository is the portable **Software Factory (SWF)** bundle and workshop kit. It implements a deterministic, playbook-driven engineering lifecycle:

`Issue/Feature -> Validated Playbook -> Per-Milestone (Build -> Review -> Test + Failure Replan) -> Stage 4 Remote GitHub Copilot PR Review -> Auto-Fix -> Gated Merge`

## Core Architecture & Components
- **Control Plane (`scripts/swf_ctl.py`)**: Python 3 standard-library CLI managing atomic run state under `<target-repo>/.swf/runs/<run-id>/state.json` and `<repo>/.swf/current_run` (plus `<swf-root>/.swf/current_target.json` when targeting a child repo from the SWF bundle root).
  - Subcommands: `init`, `validate-playbook`, `next-action`, `record-build`, `record-review`, `record-test`, `record-replan`, `record-pr`, `status`.
  - Playbook validation: `2..8` milestones (`1..20` with `--allow-large`), `<= 200,000` token ceiling per milestone (`100K–150K` target), positive build/test minutes fitting `--target-minutes`, non-empty `Exact Build Plan` and `Tests & Pass/Fail Criteria`.
  - Failure remediation: `record-replan` defaults to `requires_review_after_fix: false` (`fix_build -> test`, skipping review unless `--requires-review-after-fix` is passed) and `fix_size: "small"` (reuses warm milestone executor via `reuse_executor_agent_id`). Re-validating `PLAYBOOK.md` during `replan` preserves `fix_attempts` and `executor_agent_id`.
  - Merge gates on `record-pr --merged`: requires all milestones `done`, `copilot_approved == true`, `unresolved_threads == 0`, `ci_passed == true`, and matching `--head-sha` and `--approved-sha`.
- **Stage 4 PR Engine (`scripts/swf_pr.py`)**: Standard-library CLI for `push`, `open-pr`, `request-review`, `wait-review`, `resolve-threads`, `merge`, and `gate-cycle`.
  - Defaults to safe `--dry-run` against a local bare git remote (`--mock-dir`, `--mock-scenario clean|two_round|custom`).
  - Live GitHub mode requires explicit `--live --allow-live-repo <owner/repo>`.
  - Exit codes: `0` (success/approved/merged), `1` (error), `2` (gate refused or unresolved SHA advance), `10` (`ACTIONABLE_REVIEW_COMMENTS` from Remote Copilot review).
- **Deterministic Hooks (`.github/hooks/swf-guards.json`, `hooks/swf_hook.py`)**:
  - Wired to `preToolUse`, `postToolUse --post`, and `sessionStart --session-start` using `python3 "$COPILOT_HOOK_DIR/../../hooks/swf_hook.py"`.
  - Fail-closed JSON verdict on `preToolUse` (always exit `0` with `permissionDecision: "allow"|"deny"`).
  - Enforces workspace & `/tmp` bans, secret & automated authorship scans, dangerous command blocks, `agentType` write confinement (`swf-planner`, `swf-reviewer`, `swf-tester` restricted to `.swf/`), protected-branch (`main`/`master`) blocks, and unverified `gh pr merge` blocks against `state.json`.
  - Operator-supplied `SWF_TARGET_REPO` (validated by both `bin/swf_copilot.sh --target-repo` and `hooks/swf_hook.py` `_is_safe_target_root`) allows an external project directory while refusing `/`, `$HOME`, `/tmp`, `/var/tmp`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.copilot`, `/etc`, `/root`, and system prefixes (`/usr`, `/bin`, `/sbin`, `/lib`, `/lib64`, `/boot`, `/dev`, `/proc`, `/sys`, `/var`, `/opt`, `/srv`).
- **Skill & Custom Agents**:
  - Entry skill: `.github/skills/swf/SKILL.md` (`/swf`), plus `templates/PLAYBOOK.template.md` and `references/lifecycle-protocol.md`.
  - Six agents in `.github/agents/`: `swf-orchestrator`, `swf-planner`, `swf-executor`, `swf-reviewer`, `swf-tester`, `swf-release`.
  - Warm reuse rules: `swf-executor` stays warm (`mode: "background"`) per milestone for small fixes via `write_agent`; `swf-reviewer` and `swf-tester` also run in `mode: "background"` per milestone so post-fix verification runs delta + regression checks on the same warm instance before rotating to fresh agents on the next milestone.
- **Launcher & Portable Installer**:
  - `bin/swf_copilot.sh` (`--check`, `--target-repo <path>`)
  - `scripts/install_swf.py` (`--target <repo>`, `--verify`, `--verify-only`, `--dry-run`, `--json`)
  - `plugin.json` for `copilot plugin install .`
- **Training Kit**: `README.md`, `docs/WORKSHOP_GUIDE.md`, `docs/BUILD_PLAYBOOK.md`, and `exercises/01..03`.

## Test & Verification Commands
Run from the SWF repository root:
```bash
# Full test suite (control plane, hooks, PR engine, bundle, and optional AccessHub E2E)
python3 -m pytest tests -v

# Bundle self-check
./bin/swf_copilot.sh --check
```

## Optional Workshop Testbed (`AccessHub`) Hygiene
- Workshop facilitators and participants may optionally clone a local sample repository into `./AccessHub` (gitignored by `.gitignore`) or set `SWF_ACCESSHUB_DIR=/path/to/AccessHub`.
- **Default safety lock**: Keep `origin` push URL locked to `DISABLED_NO_PUSH` on any shared workshop checkout unless running an explicitly approved `--live` session:
  ```bash
  git -C ./AccessHub remote set-url --push origin DISABLED_NO_PUSH
  git -C ./AccessHub remote get-url --push origin   # must stay DISABLED_NO_PUSH
  git -C ./AccessHub status --porcelain             # must stay empty on main
  ```
- E2E tests (`tests/test_e2e_accesshub.py`) and hands-on exercises clone isolated bare remotes and worktrees inside `.scratch/` (never `/tmp`), reuse `./AccessHub/node_modules` when installed, skip cleanly if `./AccessHub` is absent, and clean up on teardown.
