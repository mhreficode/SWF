# Exercise 01: Happy Path — From Issue Intake to Verified Milestones on `AccessHub`

- **Estimated Time**: 30 minutes
- **Goal**: Initialize an SWF run in an isolated `AccessHub` sandbox, validate a 2-milestone Playbook (`<= 150K` tokens/milestone), verify hook role confinement, and complete **Build → Review → Test** with real Vitest tests.
- **Safety Rule**: Never modify `./AccessHub` directly or push to an upstream workshop repository. All work happens inside `.scratch/lab01/`.

---

## Step 1: Create an Isolated `AccessHub` Sandbox & Install SWF

Run from the SWF repository root (requires `./AccessHub` cloned locally with dependencies installed via `npm install`):

```bash
export SWF_ROOT="$PWD"
export LAB_DIR="$SWF_ROOT/.scratch/lab01"
rm -rf "$LAB_DIR" && mkdir -p "$LAB_DIR"

# Create local bare remote + working clone from ./AccessHub
git clone --bare "$SWF_ROOT/AccessHub" "$LAB_DIR/remote.git"
git clone "$LAB_DIR/remote.git" "$LAB_DIR/worktree"
git -C "$LAB_DIR/worktree" config user.name "Workshop Participant"
git -C "$LAB_DIR/worktree" config user.email "participant@local.invalid"

# Reuse pre-installed node_modules from ./AccessHub (or install inside the clone)
if [ -d "$SWF_ROOT/AccessHub/node_modules" ]; then
  ln -s "$SWF_ROOT/AccessHub/node_modules" "$LAB_DIR/worktree/node_modules"
  printf "node_modules\n" >> "$LAB_DIR/worktree/.git/info/exclude"
else
  (cd "$LAB_DIR/worktree" && npm install)
fi

# Install and verify the SWF bundle inside the sandbox
python3 "$SWF_ROOT/scripts/install_swf.py" --target "$LAB_DIR/worktree" --verify

# Commit SWF installation on main and push to local bare remote so feature branch starts clean
git -C "$LAB_DIR/worktree" add .github hooks scripts .gitignore
git -C "$LAB_DIR/worktree" commit -m "chore: install SWF bundle into workshop sandbox"
git -C "$LAB_DIR/worktree" push origin main
git -C "$LAB_DIR/worktree" status --porcelain
```

**Checkpoint**: Output prints `INSTALLED: synced ... SWF files`, `VERIFIED: ... OK`, and `git status --porcelain` is empty on `main`.

---

## Step 2: Initialize the Run & Feature Branch

```bash
INIT_JSON="$(python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" init \
  --repo "$LAB_DIR/worktree" \
  --issue "Add service search filter validation and helper in AccessHub" \
  --target-minutes 35 \
  --create-branch \
  --json)"
echo "$INIT_JSON"

export RUN_ID="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["run_id"])' "$INIT_JSON")"
echo "RUN_ID=$RUN_ID"
git -C "$LAB_DIR/worktree" branch --show-current
```

**Checkpoint**: `branch` starts with `swf/` and `status` is `"planning"`.

---

## Step 3: Write & Validate a 2-Milestone Playbook (`<= 150K` Tokens Each)

```bash
cat <<'EOF' > "$LAB_DIR/worktree/.swf/runs/$RUN_ID/PLAYBOOK.md"
# AccessHub Service Search Filter Playbook

## Milestone 1: Search Filter Normalization & Validation

### Token Budget
- `115,000` tokens

### Estimated Time
- `Build: 10m | Review & Test: 5m | Total: 15m`

### Exact Build Plan
- Create `apps/web/src/utils/serviceSearchFilter.ts` exporting `normalizeSearchQuery` and `validateSearchFilter`.
- Trim whitespace, collapse repeated spaces, enforce max query length (80 chars), and reject unsupported status values.
- Add Vitest unit tests in `apps/web/src/tests/serviceSearchFilter.test.ts`.

### Tests & Pass/Fail Criteria
- Command: `apps/web` Vitest run on `src/tests/serviceSearchFilter.test.ts`
- Pass Criteria: Exit code `0`; valid, blank, over-length, and invalid status inputs behave as specified.
- Fail Criteria: Non-zero exit code or unhandled edge cases.

## Milestone 2: Service List Matcher Helper

### Token Budget
- `120,000` tokens

### Estimated Time
- `Build: 12m | Review & Test: 6m | Total: 18m`

### Exact Build Plan
- Create `apps/web/src/utils/serviceSearchMatcher.ts` using `validateSearchFilter` to filter services by query and status case-insensitively.
- Add Vitest unit tests in `apps/web/src/tests/serviceSearchMatcher.test.ts`.

### Tests & Pass/Fail Criteria
- Command: `apps/web` Vitest run on `src/tests/serviceSearchMatcher.test.ts` and `src/tests/serviceSearchFilter.test.ts`
- Pass Criteria: Exit code `0` with 100% tests passing.
- Fail Criteria: Any failing assertion or regression.
EOF

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" validate-playbook \
  --repo "$LAB_DIR/worktree" \
  --run-id "$RUN_ID" \
  --playbook "$LAB_DIR/worktree/.swf/runs/$RUN_ID/PLAYBOOK.md" \
  --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

**Checkpoint**: `validate-playbook` returns `"valid": true` (`estimated_total_minutes: 33 <= 35`) and `next-action` dispatches `action: "build"`, `agent: "swf-executor"`, `milestone: 1`.

---

## Step 4: Verify Deterministic Hook Role Confinement

Observe how `hooks/swf_hook.py` allows `swf-executor` to edit `apps/web/src/` while blocking `swf-reviewer` outside `.swf/`:

```bash
# 1. swf-executor creating source file -> ALLOW
echo '{"cwd":"'"$LAB_DIR/worktree"'","agentType":"swf-executor","toolName":"create","toolArgs":{"path":"apps/web/src/utils/serviceSearchFilter.ts","file_text":"export const OK = true;\n"}}' \
  | SWF_ALLOWED_ROOT="$LAB_DIR/worktree" python3 "$LAB_DIR/worktree/hooks/swf_hook.py"

# 2. swf-reviewer attempting to edit source file -> DENY
echo '{"cwd":"'"$LAB_DIR/worktree"'","agentType":"swf-reviewer","toolName":"edit","toolArgs":{"path":"apps/web/src/utils/serviceSearchFilter.ts","old_str":"true","new_str":"false"}}' \
  | SWF_ALLOWED_ROOT="$LAB_DIR/worktree" python3 "$LAB_DIR/worktree/hooks/swf_hook.py"

# 3. swf-reviewer writing report under .swf/ -> ALLOW
echo '{"cwd":"'"$LAB_DIR/worktree"'","agentType":"swf-reviewer","toolName":"create","toolArgs":{"path":".swf/runs/'"$RUN_ID"'/milestones/m1/review-report.md","file_text":"VERDICT: PASS\nFIX_SIZE: small\n"}}' \
  | SWF_ALLOWED_ROOT="$LAB_DIR/worktree" python3 "$LAB_DIR/worktree/hooks/swf_hook.py"
```

**Checkpoint**: Calls 1 and 3 return `"permissionDecision": "allow"`; call 2 returns `"permissionDecision": "deny"`.

---

## Step 5: Execute Milestone 1 (`Build -> Review -> Test`)

Create the Milestone 1 module and Vitest unit test:

```bash
cat <<'EOF' > "$LAB_DIR/worktree/apps/web/src/utils/serviceSearchFilter.ts"
export type ServiceStatusFilter = 'all' | 'active' | 'maintenance' | 'deprecated';

export interface SearchFilterInput {
  query?: string | null;
  status?: string | null;
}

export interface ValidatedSearchFilter {
  query: string;
  status: ServiceStatusFilter;
}

const ALLOWED_STATUSES: ReadonlySet<string> = new Set([
  'all',
  'active',
  'maintenance',
  'deprecated',
]);

export function normalizeSearchQuery(raw: string | null | undefined): string {
  if (!raw) return '';
  return raw.trim().replace(/\s+/g, ' ');
}

export function validateSearchFilter(input: SearchFilterInput): ValidatedSearchFilter {
  const query = normalizeSearchQuery(input.query);
  if (query.length > 80) {
    throw new Error('Search query exceeds 80 characters');
  }
  const status = (input.status ?? 'all').trim().toLowerCase() || 'all';
  if (!ALLOWED_STATUSES.has(status)) {
    throw new Error(`Unsupported service status: ${status}`);
  }
  return { query, status: status as ServiceStatusFilter };
}
EOF

cat <<'EOF' > "$LAB_DIR/worktree/apps/web/src/tests/serviceSearchFilter.test.ts"
import { describe, expect, it } from 'vitest';
import { normalizeSearchQuery, validateSearchFilter } from '../utils/serviceSearchFilter';

describe('serviceSearchFilter', () => {
  it('normalizes whitespace in queries', () => {
    expect(normalizeSearchQuery('  payments   api  ')).toBe('payments api');
    expect(normalizeSearchQuery(null)).toBe('');
  });

  it('validates status and query length boundaries', () => {
    expect(validateSearchFilter({ query: 'auth', status: 'ACTIVE' })).toEqual({
      query: 'auth',
      status: 'active',
    });
    expect(() => validateSearchFilter({ query: 'a'.repeat(81) })).toThrow(/80 characters/);
    expect(() => validateSearchFilter({ status: 'archived' })).toThrow(/Unsupported service status/);
  });
});
EOF
```

Record Build (`--executor-agent-id exec-m1`), Review (`PASS`), execute real Vitest, and record Test (`PASS`):

```bash
python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-build \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 1 --executor-agent-id exec-m1 --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-review \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 1 --verdict PASS --json

# Run REAL AccessHub Vitest test
(cd "$LAB_DIR/worktree/apps/web" && ../../node_modules/.bin/vitest run src/tests/serviceSearchFilter.test.ts)

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" record-test \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" \
  --milestone 1 --verdict PASS --json

python3 "$LAB_DIR/worktree/scripts/swf_ctl.py" next-action \
  --repo "$LAB_DIR/worktree" --run-id "$RUN_ID" --json
```

**Checkpoint**:
- Vitest exits `0` with both tests passing.
- `next-action` advances to `milestone: 2`, `action: "build"`, `agent: "swf-executor"`, with `reuse_executor_agent_id: null` (new milestone starts a fresh executor!).

---

## Step 6: Interactive `/swf` Equivalent & Cleanup

In a live Copilot CLI or VS Code session from the SWF repository root, the entire lifecycle above runs via a single command:

```text
/swf Add service search filter validation and helper in AccessHub --time 35m --repo ./AccessHub
```

Keep `$LAB_DIR` if proceeding straight to **Exercise 02**, or clean up now:

```bash
rm -rf "$LAB_DIR"
git -C "$SWF_ROOT/AccessHub" status --porcelain                 # must be empty
git -C "$SWF_ROOT/AccessHub" remote get-url --push origin       # must be DISABLED_NO_PUSH
```
