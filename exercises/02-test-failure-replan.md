# Exercise 02: Test Failure → Planner Remediation → Warm-Executor Fast Fix (Skip Review)

- **Estimated Time**: 25 minutes
- **Goal**: Observe how SWF handles a real Vitest failure in Milestone 2: `swf-tester` fails → `swf-planner` replans with `requires_review_after_fix: false` and `fix_size: small` → `next-action` reuses the warm milestone `swf-executor` (`reuse_executor_agent_id`) → `record-build` skips redundant review straight to `test` → warm `swf-tester` verifies delta + regression!
- **Prerequisite**: Continue using `$LAB_DIR` and `$RUN_ID` from Exercise 01 (or complete Exercise 01 Steps 1–5 first).

---

## Step 1: Introduce a Milestone 2 Implementation with a Deliberate Bug

Create `serviceSearchMatcher.ts` with a case-sensitivity bug (forgetting `.toLowerCase()` on `service.name`) and a thorough Vitest suite:

```bash
cat <<'EOF' > "$LAB_DIR/worktree/apps/web/src/utils/serviceSearchMatcher.ts"
import { validateSearchFilter, type SearchFilterInput } from './serviceSearchFilter';

export interface CatalogService {
  id: string;
  name: string;
  status: 'active' | 'maintenance' | 'deprecated';
}

export function filterCatalogServices(
  services: CatalogService[],
  input: SearchFilterInput,
): CatalogService[] {
  const { query, status } = validateSearchFilter(input);
  const needle = query.toLowerCase();
  return services.filter((svc) => {
    const statusOk = status === 'all' || svc.status === status;
    // Deliberate bug: missing .toLowerCase() on svc.name!
    const queryOk = !needle || svc.name.includes(needle);
    return statusOk && queryOk;
  });
}
EOF

cat <<'EOF' > "$LAB_DIR/worktree/apps/web/src/tests/serviceSearchMatcher.test.ts"
import { describe, expect, it } from 'vitest';
import { filterCatalogServices, type CatalogService } from '../utils/serviceSearchMatcher';

const SAMPLE: CatalogService[] = [
  { id: '1', name: 'Payments API', status: 'active' },
  { id: '2', name: 'Identity Gateway', status: 'maintenance' },
  { id: '3', name: 'Legacy Billing', status: 'deprecated' },
];

describe('filterCatalogServices', () => {
  it('matches service names case-insensitively', () => {
    const matched = filterCatalogServices(SAMPLE, { query: '  PAYMENTS  ', status: 'active' });
    expect(matched.map((s) => s.id)).toEqual(['1']);
  });

  it('filters by status when query is empty', () => {
    const matched = filterCatalogServices(SAMPLE, { query: '', status: 'maintenance' });
    expect(matched.map((s) => s.id)).toEqual(['2']);
  });
});
EOF
```

---

## Step 2: Record Build & Review Pass, Then Watch Real Vitest Fail

```bash
# Record Milestone 2 build with warm executor ID `exec-m2`
python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-build \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 2 --executor-agent-id exec-m2 --json

# Review passes (misses subtle runtime case-sensitivity edge case)
python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-review \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 2 --verdict PASS --json

# Run REAL Vitest — expect non-zero exit code!
(cd "$LAB_DIR/worktree/apps/web" && ../../node_modules/.bin/vitest run src/tests/serviceSearchMatcher.test.ts) || echo "EXPECTED_VITEST_FAIL=$?"
```

Now record the test failure in `swf_ctl.py` and inspect `next-action`:

```bash
python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-test \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 2 --verdict FAIL --notes "Case-insensitive search failed for 'PAYMENTS'" --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

**Checkpoint**: `next-action` returns:
- `"action": "replan"`
- `"agent": "swf-planner"`
- `"fix_attempts": 1`

---

## Step 3: Planner Remediates & Re-Validates Playbook (Preserving `fix_attempts`)

Write the remediation plan, confirm re-validating `PLAYBOOK.md` preserves `fix_attempts: 1` and `executor_agent_id: "exec-m2"`, and call `record-replan`:

```bash
cat <<'EOF' > "$LAB_DIR/worktree/.swf/runs/$RUN_ID/milestones/m2/remediation-1.md"
# Milestone 2 Remediation (Attempt 1)
- Root cause: `serviceSearchMatcher.ts` compared `svc.name.includes(needle)` without lowercasing `svc.name`.
- Fix: Change to `svc.name.toLowerCase().includes(needle)`.
- fix_size: small (reuse warm milestone executor `exec-m2`).
- requires_review_after_fix: false (localized 1-line bug fix; delta + regression test verification is sufficient).
EOF

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" validate-playbook \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --playbook "$LAB_DIR/worktree/.swf/runs/$RUN_ID/PLAYBOOK.md" --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-replan \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 2 \
  --plan-file "$LAB_DIR/worktree/.swf/runs/$RUN_ID/milestones/m2/remediation-1.md" \
  --fix-size small \
  --no-requires-review-after-fix \
  --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

**Checkpoint**: `next-action` returns:
- `"action": "fix_build"`
- `"agent": "swf-executor"`
- `"reuse_executor_agent_id": "exec-m2"` (same warm executor!)
- `"requires_review_after_fix": false`

---

## Step 4: Apply Small Fix → Verify Skip-Review → Run Delta & Regression Vitest

Apply the 1-line fix and record `record-build`:

```bash
python3 -c '
from pathlib import Path
p = Path("'"$LAB_DIR"'/worktree/apps/web/src/utils/serviceSearchMatcher.ts")
p.write_text(p.read_text().replace("svc.name.includes(needle)", "svc.name.toLowerCase().includes(needle)"))
'

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-build \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 2 --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

**Checkpoint**: `next-action` jumps **directly to `"action": "test"` (`swf-tester`)**, skipping redundant `"review"`!

Run both Milestone 1 and Milestone 2 Vitest suites (delta + regression verification) and record `PASS`:

```bash
(cd "$LAB_DIR/worktree/apps/web" && ../../node_modules/.bin/vitest run \
  src/tests/serviceSearchMatcher.test.ts src/tests/serviceSearchFilter.test.ts)

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-test \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 2 --verdict PASS --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

**Checkpoint**:
- All Vitest tests exit `0`.
- `state.status` is now `"awaiting_pr"` and `next-action` returns `"action": "pr_push_review_merge"`, `"agent": "swf-release"`.

Keep `$LAB_DIR` and `$RUN_ID` to continue directly into **Exercise 03**!
