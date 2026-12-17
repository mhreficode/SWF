# SWF Lifecycle Protocol Reference

## 1. Deterministic State Machine

```text
                    +----------+
                    |   init   |  (status: planning)
                    +----+-----+
                         |
                         v
                 [swf-planner]  -->  validate-playbook
                         |
                         v
   +============== Per-Milestone Loop (M1 .. Mk) ==============+
   |                                                           |
   |  +---------+     record-build     +----------+            |
   |  |  build  | -------------------> |  review  |            |
   |  +----+----+   (agent_id saved)   +----+-----+            |
   |       ^                                |                  |
   |       | REJECT (fix_size=small ->      | PASS / APPROVE   |
   |       |   reuse_executor_agent_id;     v                  |
   |       |   fix_size=large -> fresh) +-------+              |
   |       +----------------------------| test  |              |
   |                                    +---+---+              |
   |                                        |                  |
   |                     +------------------+------------------+
   |                     | FAIL (<= max_fix)                   | PASS
   |                     v                                     v
   |                +--------+                           +----------+
   |                | replan | [new swf-planner]         |   done   |
   |                +----+---+                           +----+-----+
   |                     | record-replan                      |
   |                     | (requires_review_after_fix=false,  | next Mi or
   |                     |  fix_size=small|large)             | awaiting_pr
   |                     v                                    |
   |                +-----------+                             |
   |                | fix_build | --(default)--> test         |
   |                +-----------+ --(if req rev)--> review    |
   |                                                          |
   |  * Exceeding max_fix_attempts -> status: halted (exit 2) |
   +==========================================================+
                         |
                         v (all milestones done -> awaiting_pr)
             +------------------------+
             |  pr_push_review_merge  |  [swf-release / swf_pr.py]
             +-----------+------------+
                         |
         push -> open-pr -> request-review -> wait-review
                         |
            +------------+-------------+
            | exit 10                  | exit 0 (approved + 0 threads + CI green)
            v                          v
     Fix via swf-executor        swf_pr.py merge
     -> swf-tester -> commit     -> state.json merged
     -> push -> resolve-threads        |
     -> re-run gate-cycle              v
                                 +----------+
                                 | complete |
                                 +----------+
```

## 2. Standard Exit Codes

| Script | Code | Meaning | Orchestrator Response |
| :--- | :---: | :--- | :--- |
| `swf_ctl.py` | `0` | Success / valid transition | Proceed with returned `next-action` |
| `swf_ctl.py` | `1` | Validation or usage error | Fix invalid inputs or Playbook errors |
| `swf_ctl.py` | `2` | Circuit breaker (`halted`) or merge gate refused | Escalate to operator or satisfy unmet gates |
| `swf_pr.py` | `0` | Subcommand succeeded / Remote Copilot approved / PR merged | Proceed or finish run |
| `swf_pr.py` | `1` | Error (missing `--allow-live-repo`, git/gh error, timeout) | Diagnose command error before retrying |
| `swf_pr.py` | `2` | Gate refused (unmet merge gate or `resolve-threads` without new commit) | Commit fix or satisfy unmet merge gates |
| `swf_pr.py` | `10` | `ACTIONABLE_REVIEW_COMMENTS` from Remote Copilot review | Fix threads -> test -> commit -> push -> `resolve-threads` -> re-run `gate-cycle` |

## 3. Milestone Sizing Heuristics (`150K–200K` Token Target)

- **Sweet spot**: `100,000 – 150,000` estimated executor tokens per milestone; hard validator ceiling is `200,000`.
- **Avoid micro-milestones**: Do not split trivial single-file edits into separate milestones — each milestone incurs review and test overhead. Standard runs should have `2..8` milestones (use `--allow-large` only for truly large multi-subsystem deliverables).
- **Avoid monoliths**: Split work across natural verification boundaries (e.g., `M1: Schema & Validators`, `M2: Service & API`, `M3: UI & E2E Tests`) so each milestone has a fast, deterministic test gate and keeps executor context well under `200K` tokens.
- **Timeline realism**: Sum of milestone `estimated_minutes` must not exceed `--target-minutes` when supplied by the user. When omitted, propose a fast, realistic, high-quality schedule with explicit `Build` and `Review & Test` minutes.

## 4. Same-Executor Fast Fix Rule

1. Launch a fresh `swf-executor` (`mode: "background"`) at the start of every milestone `M_i` and record its `agent_id` in `record-build --executor-agent-id <id>`.
2. On a `review` `REJECT` or `test` `FAIL` -> `replan`:
   - `fix_size == "small"` (default): `swf_ctl.py next-action` emits `reuse_executor_agent_id: "<id>"`. Send the fix directly to that warm executor via `write_agent` so it retains file context and resolves the issue quickly.
   - `fix_size == "large"`: `swf_ctl.py next-action` emits `reuse_executor_agent_id: null`. Spawn a fresh `swf-executor` with clean context.
3. Advancing from `M_i` (`done`) to `M_{i+1}` always clears warm reuse and starts a fresh `swf-executor`.

## 5. Remediation & Stage 4 PR Gate Rules

- **Skip-review default after test-failure fix**: `record-replan` defaults to `requires_review_after_fix: false` (`fix_build -> test`). Opt in via `--requires-review-after-fix` only when the remediation changes architecture, public API contracts, or security boundaries.
- **Remote Copilot `COMMENTED` nuance**: GitHub Copilot Code Review frequently submits review state `COMMENTED` even on clean PRs. `swf_pr.py` treats `COMMENTED` on the current `head_sha` as approved ONLY when `unresolved_copilot_threads == 0` and the review body has no blocking markers.
- **Mandatory Merge Gate** (enforced by both `swf_pr.py`, `swf_ctl.py`, and `hooks/swf_hook.py`):
  1. Every milestone in `state.json` is in phase `done`.
  2. `pr.copilot_approved == true`.
  3. `pr.unresolved_threads == 0`.
  4. `pr.ci_passed == true`.
  5. `pr.approved_sha == pr.head_sha == current git HEAD`.
