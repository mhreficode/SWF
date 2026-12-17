# Exercise 03: Stage 4 Remote GitHub Copilot PR Review → Fix → Gated Merge Loop

- **Estimated Time**: 25 minutes
- **Goal**: Verify the premature merge hook gate, execute a 2-round simulated Remote GitHub Copilot PR review via `scripts/swf_pr.py gate-cycle --dry-run`, address Round 1 inline review feedback (`exit 10`), prove SHA-advance enforcement on `resolve-threads`, and complete Round 2 approval & merge into the local bare git remote (`exit 0`, `status: "merged"`, `next-action == "complete"`).
- **Prerequisite**: Continue with `$LAB_DIR` and `$RUN_ID` from Exercise 02 (all milestones `done`, `status == "awaiting_pr"`).

---

## Step 1: Commit Milestone Work & Verify Premature Merge Is Blocked

Commit all feature work on the `swf/...` branch first:

```bash
git -C "$LAB_DIR/worktree" add apps/web/src/utils/serviceSearchFilter.ts \
  apps/web/src/tests/serviceSearchFilter.test.ts \
  apps/web/src/utils/serviceSearchMatcher.ts \
  apps/web/src/tests/serviceSearchMatcher.test.ts
git -C "$LAB_DIR/worktree" commit -m "feat: add AccessHub service search filter and matcher"
```

Verify BOTH `hooks/swf_hook.py` and `scripts/swf_ctl.py record-pr --merged` refuse premature merge before Remote Copilot approves:

```bash
# 1. Hook blocks `gh pr merge` before approval -> permissionDecision: "deny"
echo '{"cwd":"'"$LAB_DIR/worktree"'","agentType":"swf-release","toolName":"bash","toolArgs":{"command":"gh pr merge 1 --squash"}}' \
  | SWF_ALLOWED_ROOT="$LAB_DIR/worktree" python3 "$LAB_DIR/worktree/hooks/swf_hook.py"

# 2. Control plane refuses --merged before head_sha == approved_sha + approval -> exit 2
python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-pr \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --head-sha "$(git -C "$LAB_DIR/worktree" rev-parse HEAD)" \
  --merged --json || echo "EXPECTED_MERGE_GATE_REFUSED=$?"
```

**Checkpoint**: Hook returns `"permissionDecision": "deny"`; `record-pr --merged` exits `2` with `unmet_gates`.

---

## Step 2: Run Round 1 `swf_pr.py gate-cycle --dry-run` (Actionable Review Thread)

Run `gate-cycle` with `--mock-scenario two_round`. It pushes the branch to `$LAB_DIR/remote.git`, opens mock PR #1, requests Remote Copilot review, and simulates `copilot-pull-request-reviewer[bot]` posting thread `PRRT_mock_1`:

```bash
export MOCK_DIR="$LAB_DIR/worktree/.swf/runs/$RUN_ID/pr/mock"

python3 "$LAB_DIR/worktree/scripts/swf_pr.py" gate-cycle \
  --repo "$LAB_DIR/worktree" \
  --run-id "$RUN_ID" \
  --dry-run \
  --mock-dir "$MOCK_DIR" \
  --mock-scenario two_round \
  --title "Add AccessHub service search filter and matcher" || echo "ROUND1_EXIT=$?"
```

Inspect the captured round report:

```bash
cat "$LAB_DIR/worktree/.swf/runs/$RUN_ID/pr/round-1.json"
```

**Checkpoint**: `gate-cycle` exits `10` (`ACTIONABLE_REVIEW_COMMENTS`) and `round-1.json` lists thread `PRRT_mock_1` from `copilot-pull-request-reviewer[bot]`.

---

## Step 3: Observe SHA-Advance Guard, Fix Thread, Re-Test, Commit & Resolve

First, confirm `resolve-threads` refuses to resolve a `"fixed"` thread before a new commit advances `HEAD`:

```bash
python3 "$LAB_DIR/worktree/scripts/swf_pr.py" resolve-threads \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --dry-run --mock-dir "$MOCK_DIR" \
  --thread-ids PRRT_mock_1 || echo "EXPECTED_SHA_GUARD_EXIT=$?"
```

Now apply a clean hardening improvement (strip control characters in `normalizeSearchQuery`), verify real Vitest passes, commit, push, and resolve `PRRT_mock_1`:

```bash
python3 -c '
from pathlib import Path
p = Path("'"$LAB_DIR"'/worktree/apps/web/src/utils/serviceSearchFilter.ts")
src = p.read_text()
p.write_text(src.replace("raw.trim().replace(/\\s+/g, '\'' '\'')", "raw.replace(/[\\u0000-\\u001F]/g, '\'' '\'').trim().replace(/\\s+/g, '\'' '\'')"))
'

(cd "$LAB_DIR/worktree/apps/web" && ../../node_modules/.bin/vitest run \
  src/tests/serviceSearchFilter.test.ts src/tests/serviceSearchMatcher.test.ts)

git -C "$LAB_DIR/worktree" add apps/web/src/utils/serviceSearchFilter.ts
git -C "$LAB_DIR/worktree" commit -m "fix: sanitize control characters in search filter query"

python3 "$LAB_DIR/worktree/scripts/swf_pr.py" push \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --dry-run --mock-dir "$MOCK_DIR"

python3 "$LAB_DIR/worktree/scripts/swf_pr.py" resolve-threads \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --dry-run --mock-dir "$MOCK_DIR" \
  --thread-ids PRRT_mock_1
```

**Checkpoint**: Vitest exits `0`; `resolve-threads` exits `0` with `"unresolved_threads": 0`.

---

## Step 4: Run Round 2 `gate-cycle` → Approval, Merge & Final Verification

```bash
python3 "$LAB_DIR/worktree/scripts/swf_pr.py" gate-cycle \
  --repo "$LAB_DIR/worktree" \
  --run-id "$RUN_ID" \
  --dry-run \
  --mock-dir "$MOCK_DIR" \
  --mock-scenario two_round

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" status \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

Verify the commit truly landed on `main` in the bare remote, and that `swf_hook.py` now allows merge state:

```bash
git --git-dir "$LAB_DIR/remote.git" show main:apps/web/src/utils/serviceSearchFilter.ts | grep "001F"

echo '{"cwd":"'"$LAB_DIR/worktree"'","agentType":"swf-release","toolName":"bash","toolArgs":{"command":"gh pr merge 1 --squash"}}' \
  | SWF_ALLOWED_ROOT="$LAB_DIR/worktree" python3 "$LAB_DIR/worktree/hooks/swf_hook.py"
```

**Checkpoint**:
- Round 2 `gate-cycle` exits `0` with `"merged": true`.
- `next-action` returns `"action": "complete"` and `status` shows `"status": "merged"` with `approved_sha == head_sha`.
- `remote.git`'s `main` branch contains the sanitized `serviceSearchFilter.ts`.
- `swf_hook.py` returns `"permissionDecision": "allow"`.

---

## Step 5: Live GitHub Production Reference & Lab Cleanup

When running against a real GitHub repository you own (never a shared upstream workshop repo), switch `--dry-run` to `--live --allow-live-repo <owner/repo>`:

```bash
python3 scripts/swf_pr.py gate-cycle \
  --repo /path/to/your-repo \
  --live \
  --allow-live-repo <owner/repo>
```

Clean up the lab sandbox and confirm `./AccessHub` remains untouched:

```bash
rm -rf "$LAB_DIR"
git -C "$SWF_ROOT/AccessHub" status --porcelain                 # expected: empty
git -C "$SWF_ROOT/AccessHub" remote get-url --push origin       # expected: DISABLED_NO_PUSH
```
