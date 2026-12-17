"""End-to-end Software Factory (SWF) lifecycle test against an isolated AccessHub worktree.

Exercises the complete Stage 1 -> Stage 2 -> Stage 3 -> Stage 4 workflow:
- Installs SWF into an isolated git clone of AccessHub backed by a local bare remote.
- Runs real AccessHub Vitest unit tests offline via symlinked node_modules.
- Verifies deterministic hook role confinement (swf-executor vs swf-reviewer) and PR merge gate.
- Exercises Milestone 1 happy path, Milestone 2 test failure -> Planner remediation ->
  warm-executor fast fix (skipping redundant review) -> Vitest pass, and Stage 4 two-round
  simulated Remote Copilot PR review -> fix -> approval -> bare-remote merge.
- Confirms the reference AccessHub checkout remains clean on main with its push URL unchanged.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

SWF_ROOT = Path(__file__).resolve().parent.parent
ACCESSHUB_SRC = Path(os.environ.get("SWF_ACCESSHUB_DIR", str(SWF_ROOT / "AccessHub"))).expanduser().resolve()
SCRATCH_PARENT = SWF_ROOT / ".scratch" / "e2e_accesshub"
INSTALL_SCRIPT = SWF_ROOT / "scripts" / "install_swf.py"
PYTHON_BIN = sys.executable


PLAYBOOK_INITIAL = """# AccessHub Service Search Filter Playbook

## Milestone 1: Search Filter Normalization & Validation

### Token Budget
- `115,000` tokens

### Estimated Time
- `Build: 10m | Review & Test: 5m | Total: 15m`

### Exact Build Plan
- Create `apps/web/src/utils/serviceSearchFilter.ts` exporting `normalizeSearchQuery` and `validateSearchFilter`.
- Trim whitespace, collapse internal whitespace, reject queries longer than 80 characters, and validate service status values (`all`, `active`, `maintenance`, `deprecated`).
- Add Vitest tests in `apps/web/src/tests/serviceSearchFilter.test.ts`.

### Tests & Pass/Fail Criteria
- Command: Run `vitest run src/tests/serviceSearchFilter.test.ts` in `apps/web`.
- Pass Criteria: Exit code 0; valid, blank, over-length, and unsupported status inputs all pass assertions.
- Fail Criteria: Non-zero exit code or unhandled edge cases.

## Milestone 2: Service Catalog Matcher Helper

### Token Budget
- `120,000` tokens

### Estimated Time
- `Build: 12m | Review & Test: 6m | Total: 18m`

### Exact Build Plan
- Create `apps/web/src/utils/serviceSearchMatcher.ts` using `validateSearchFilter` to filter catalog services by status and case-insensitive name match.
- Add Vitest tests in `apps/web/src/tests/serviceSearchMatcher.test.ts`.

### Tests & Pass/Fail Criteria
- Command: Run `vitest run src/tests/serviceSearchMatcher.test.ts src/tests/serviceSearchFilter.test.ts` in `apps/web`.
- Pass Criteria: Exit code 0 with 100% tests green.
- Fail Criteria: Any failing assertion or regression in Milestone 1 tests.
"""

PLAYBOOK_REMEDIATED = PLAYBOOK_INITIAL.replace(
    "case-insensitive name match.",
    "case-insensitive name match (lowercasing both needle and service name).",
)


M1_FILTER_TS = """export type ServiceStatusFilter = 'all' | 'active' | 'maintenance' | 'deprecated';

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
  return raw.trim().replace(/\\s+/g, ' ');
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
"""

M1_FILTER_TS_PR_FIXED = M1_FILTER_TS.replace(
    "return raw.trim().replace(/\\s+/g, ' ');",
    "return raw.replace(/[\\u0000-\\u001F]/g, ' ').trim().replace(/\\s+/g, ' ');",
)

M1_FILTER_TEST_TS = """import { describe, expect, it } from 'vitest';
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
"""

M1_FILTER_TEST_TS_PR_FIXED = M1_FILTER_TEST_TS.replace(
    "expect(normalizeSearchQuery(null)).toBe('');",
    "expect(normalizeSearchQuery(null)).toBe('');\n    expect(normalizeSearchQuery('pay\\u0007ments\\tapi')).toBe('pay ments api');",
)

M2_MATCHER_BUGGY_TS = """import { validateSearchFilter, type SearchFilterInput } from './serviceSearchFilter';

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
    // Deliberate bug for Milestone 2 test failure: omits .toLowerCase() on svc.name.
    const queryOk = !needle || svc.name.includes(needle);
    return statusOk && queryOk;
  });
}
"""

M2_MATCHER_FIXED_TS = M2_MATCHER_BUGGY_TS.replace(
    "const queryOk = !needle || svc.name.includes(needle);",
    "const queryOk = !needle || svc.name.toLowerCase().includes(needle);",
)

M2_MATCHER_TEST_TS = """import { describe, expect, it } from 'vitest';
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
"""


def _run(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["git", "-C", str(repo), *args], cwd=repo, check=check)


def _run_json_cli(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    expected_rc: int = 0,
) -> dict[str, Any]:
    proc = _run(cmd, cwd=cwd, env=env, check=False)
    assert proc.returncode == expected_rc, (
        f"Expected exit {expected_rc}, got {proc.returncode} for {' '.join(cmd)}\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return json.loads(proc.stdout.strip())


def _run_hook(
    hook_script: Path,
    payload: dict[str, Any],
    *,
    worktree: Path,
) -> dict[str, Any]:
    env = dict(os.environ)
    for key in (
        "SWF_ALLOWED_ROOT",
        "SWF_AGENT_ROLE",
        "SWF_AUDIT_LOG_DIR",
        "SWF_ALLOW_MAIN_COMMIT",
        "SWF_BUNDLE_ROOT",
        "SWF_TARGET_REPO",
    ):
        env.pop(key, None)
    env["SWF_ALLOWED_ROOT"] = str(worktree)
    env["SWF_BUNDLE_ROOT"] = str(worktree)
    env["SWF_AUDIT_LOG_DIR"] = str(worktree / ".swf" / "logs")

    proc = _run(
        [PYTHON_BIN, str(hook_script)],
        cwd=worktree,
        env=env,
        stdin_text=json.dumps(payload),
        check=True,
    )
    return json.loads(proc.stdout.strip())


def _run_vitest(worktree: Path, test_files: list[str]) -> subprocess.CompletedProcess[str]:
    vitest_bin = worktree / "node_modules" / ".bin" / "vitest"
    assert vitest_bin.exists(), f"Vitest binary missing at {vitest_bin}"
    env = dict(os.environ)
    env["CI"] = "true"
    return _run(
        [str(vitest_bin), "run", *test_files],
        cwd=worktree / "apps" / "web",
        env=env,
        check=False,
    )


@pytest.fixture()
def accesshub_sandbox() -> dict[str, Any]:
    """Create an isolated AccessHub bare remote + worktree under .scratch/."""
    if not (ACCESSHUB_SRC / ".git").exists():
        pytest.skip(
            f"Optional AccessHub testbed not present at {ACCESSHUB_SRC}; "
            "clone AccessHub into ./AccessHub or set SWF_ACCESSHUB_DIR to run this E2E test."
        )
    source_nm = ACCESSHUB_SRC / "node_modules"
    if not (source_nm / ".bin" / "vitest").exists():
        pytest.skip(
            f"AccessHub dependencies not installed at {source_nm}; "
            "run `npm install` in AccessHub to run this E2E test."
        )

    initial_push_url = _git(ACCESSHUB_SRC, "remote", "get-url", "--push", "origin", check=False).stdout.strip()

    SCRATCH_PARENT.mkdir(parents=True, exist_ok=True)
    sandbox = SCRATCH_PARENT / f"run_{uuid.uuid4().hex[:10]}"
    sandbox.mkdir(parents=True, exist_ok=True)

    remote_git = sandbox / "remote.git"
    worktree = sandbox / "worktree"

    try:
        _run(["git", "clone", "--bare", str(ACCESSHUB_SRC), str(remote_git)], cwd=sandbox)
        _run(["git", "clone", str(remote_git), str(worktree)], cwd=sandbox)
        _git(worktree, "config", "user.name", "SWF E2E Runner")
        _git(worktree, "config", "user.email", "swf-e2e@local.invalid")

        # Symlink pre-installed node_modules from ACCESSHUB_SRC and exclude symlinks from git.
        exclude_entries: list[str] = ["node_modules"]
        (worktree / "node_modules").symlink_to(source_nm)
        for app_name in ("web", "api"):
            src_app_nm = ACCESSHUB_SRC / "apps" / app_name / "node_modules"
            dst_app_nm = worktree / "apps" / app_name / "node_modules"
            if src_app_nm.is_dir() and not dst_app_nm.exists():
                dst_app_nm.symlink_to(src_app_nm)
                exclude_entries.append(f"apps/{app_name}/node_modules")

        exclude_file = worktree / ".git" / "info" / "exclude"
        existing_exclude = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
        exclude_file.write_text(
            existing_exclude.rstrip("\n") + "\n" + "\n".join(exclude_entries) + "\n",
            encoding="utf-8",
        )

        # Install SWF bundle into the isolated AccessHub worktree and verify.
        install_res = _run_json_cli(
            [
                PYTHON_BIN,
                str(INSTALL_SCRIPT),
                "--source",
                str(SWF_ROOT),
                "--target",
                str(worktree),
                "--verify",
                "--json",
            ],
            cwd=SWF_ROOT,
        )
        assert install_res["ok"] is True
        assert install_res["verify"]["verified"] is True

        # Commit SWF installation on main and push to local bare remote so feature branch diffs stay clean.
        _git(worktree, "add", ".github", "hooks", "scripts", ".gitignore")
        _git(worktree, "commit", "-m", "chore: install SWF bundle into E2E sandbox")
        _git(worktree, "push", "origin", "main")

        yield {
            "sandbox": sandbox,
            "remote_git": remote_git,
            "worktree": worktree,
            "initial_push_url": initial_push_url,
        }
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
        # Remove parent directory if empty so .scratch stays clean.
        if SCRATCH_PARENT.is_dir():
            try:
                next(SCRATCH_PARENT.iterdir())
            except StopIteration:
                SCRATCH_PARENT.rmdir()


def test_e2e_accesshub_full_lifecycle(accesshub_sandbox: dict[str, Any]) -> None:
    sandbox = accesshub_sandbox["sandbox"]
    remote_git = accesshub_sandbox["remote_git"]
    worktree = accesshub_sandbox["worktree"]

    ctl = worktree / "scripts" / "swf_ctl.py"
    pr_cli = worktree / "scripts" / "swf_pr.py"
    hook = worktree / "hooks" / "swf_hook.py"

    cli_env = dict(os.environ)
    cli_env["SWF_BUNDLE_ROOT"] = str(worktree)
    cli_env["SWF_ALLOWED_ROOT"] = str(sandbox)

    # ------------------------------------------------------------------
    # Step 1: Initialize run and create feature branch swf/...
    # ------------------------------------------------------------------
    init_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "init",
            "--repo",
            str(worktree),
            "--issue",
            "Add service search filter validation and helper in AccessHub",
            "--target-minutes",
            "35",
            "--create-branch",
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )
    run_id = init_res["run_id"]
    branch = init_res["branch"]
    assert branch.startswith("swf/")
    assert _git(worktree, "branch", "--show-current").stdout.strip() == branch

    # ------------------------------------------------------------------
    # Step 2: Write realistic 2-milestone Playbook & validate
    # ------------------------------------------------------------------
    run_dir = worktree / ".swf" / "runs" / run_id
    playbook_path = run_dir / "PLAYBOOK.md"
    playbook_path.write_text(PLAYBOOK_INITIAL, encoding="utf-8")

    val_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "validate-playbook",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--playbook",
            str(playbook_path),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )
    assert val_res["valid"] is True
    assert val_res["milestone_count"] == 2
    assert val_res["estimated_total_minutes"] <= 35

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "build"
    assert na["agent"] == "swf-executor"
    assert na["milestone"] == 1

    # ------------------------------------------------------------------
    # Step 3: Milestone 1 Happy Path + Hook Role Confinement + Real Vitest
    # ------------------------------------------------------------------
    m1_module_rel = "apps/web/src/utils/serviceSearchFilter.ts"
    m1_test_rel = "apps/web/src/tests/serviceSearchFilter.test.ts"
    m1_review_rel = f".swf/runs/{run_id}/milestones/m1/review-report.md"

    # swf-executor ALLOWED to create source and test files inside AccessHub
    verdict_exec_src = _run_hook(
        hook,
        {
            "cwd": str(worktree),
            "agentType": "swf-executor",
            "toolName": "create",
            "toolArgs": {"path": m1_module_rel, "file_text": M1_FILTER_TS},
        },
        worktree=worktree,
    )
    assert verdict_exec_src["permissionDecision"] == "allow"

    verdict_exec_test = _run_hook(
        hook,
        {
            "cwd": str(worktree),
            "agentType": "swf-executor",
            "toolName": "create",
            "toolArgs": {"path": m1_test_rel, "file_text": M1_FILTER_TEST_TS},
        },
        worktree=worktree,
    )
    assert verdict_exec_test["permissionDecision"] == "allow"

    # swf-reviewer DENIED editing source code outside .swf/
    verdict_rev_src = _run_hook(
        hook,
        {
            "cwd": str(worktree),
            "agentType": "swf-reviewer",
            "toolName": "edit",
            "toolArgs": {
                "path": m1_module_rel,
                "old_str": "80",
                "new_str": "120",
            },
        },
        worktree=worktree,
    )
    assert verdict_rev_src["permissionDecision"] == "deny"
    assert "swf-reviewer" in verdict_rev_src["permissionDecisionReason"]

    # swf-reviewer ALLOWED writing review report inside .swf/
    verdict_rev_swf = _run_hook(
        hook,
        {
            "cwd": str(worktree),
            "agentType": "swf-reviewer",
            "toolName": "create",
            "toolArgs": {
                "path": m1_review_rel,
                "file_text": "Milestone 1 review complete.\nVERDICT: PASS\nFIX_SIZE: small\n",
            },
        },
        worktree=worktree,
    )
    assert verdict_rev_swf["permissionDecision"] == "allow"

    # Write Milestone 1 module + Vitest test
    (worktree / m1_module_rel).write_text(M1_FILTER_TS, encoding="utf-8")
    (worktree / m1_test_rel).write_text(M1_FILTER_TEST_TS, encoding="utf-8")

    m1_summary = run_dir / "milestones" / "m1" / "build-summary.md"
    m1_summary.write_text("# M1 Build\nAdded serviceSearchFilter.ts and unit tests.\n", encoding="utf-8")
    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-build",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "1",
            "--executor-agent-id",
            "exec-m1",
            "--summary-file",
            str(m1_summary),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "review"
    assert na["agent"] == "swf-reviewer"

    m1_review = worktree / m1_review_rel
    m1_review.write_text("Milestone 1 clean.\nVERDICT: PASS\nFIX_SIZE: small\n", encoding="utf-8")
    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-review",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "1",
            "--verdict",
            "PASS",
            "--report-file",
            str(m1_review),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "test"
    assert na["agent"] == "swf-tester"

    # Execute REAL Vitest test + AccessHub baseline permissions suite inside worktree
    m1_vitest = _run_vitest(
        worktree,
        ["src/tests/serviceSearchFilter.test.ts", "src/tests/permissions.test.ts"],
    )
    assert m1_vitest.returncode == 0, f"M1 Vitest failed:\n{m1_vitest.stdout}\n{m1_vitest.stderr}"

    m1_test_rep = run_dir / "milestones" / "m1" / "test-report.md"
    m1_test_rep.write_text("Vitest exited 0.\nTEST_VERDICT: PASS\n", encoding="utf-8")
    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-test",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "1",
            "--verdict",
            "PASS",
            "--report-file",
            str(m1_test_rep),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "build"
    assert na["agent"] == "swf-executor"
    assert na["milestone"] == 2
    assert na["reuse_executor_agent_id"] is None

    # ------------------------------------------------------------------
    # Step 4: Milestone 2 Test Failure -> Planner Remediation ->
    #         Warm-Executor Fast Fix (Skip Review) -> Real Vitest Pass
    # ------------------------------------------------------------------
    m2_module_rel = "apps/web/src/utils/serviceSearchMatcher.ts"
    m2_test_rel = "apps/web/src/tests/serviceSearchMatcher.test.ts"
    (worktree / m2_module_rel).write_text(M2_MATCHER_BUGGY_TS, encoding="utf-8")
    (worktree / m2_test_rel).write_text(M2_MATCHER_TEST_TS, encoding="utf-8")

    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-build",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "2",
            "--executor-agent-id",
            "exec-m2",
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-review",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "2",
            "--verdict",
            "PASS",
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    # Real Vitest MUST FAIL on deliberate case-sensitivity bug
    m2_vitest_fail = _run_vitest(worktree, ["src/tests/serviceSearchMatcher.test.ts"])
    assert m2_vitest_fail.returncode != 0, "Expected deliberate M2 bug to fail Vitest"

    m2_fail_rep = run_dir / "milestones" / "m2" / "test-report.md"
    m2_fail_rep.write_text(
        "serviceSearchMatcher.test.ts failed case-insensitive match.\nTEST_VERDICT: FAIL\n",
        encoding="utf-8",
    )
    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-test",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "2",
            "--verdict",
            "FAIL",
            "--report-file",
            str(m2_fail_rep),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "replan"
    assert na["agent"] == "swf-planner"
    assert na["fix_attempts"] == 1

    # Planner updates PLAYBOOK.md, re-validates (preserving fix_attempts == 1 & exec-m2),
    # and records remediation with defaults (requires_review_after_fix=False, fix_size="small").
    playbook_path.write_text(PLAYBOOK_REMEDIATED, encoding="utf-8")
    reval_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "validate-playbook",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--playbook",
            str(playbook_path),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )
    assert reval_res["valid"] is True

    state_after_reval = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    m2_state = next(m for m in state_after_reval["milestones"] if m["id"] == 2)
    assert m2_state["fix_attempts"] == 1
    assert m2_state["executor_agent_id"] == "exec-m2"

    remediation_path = run_dir / "milestones" / "m2" / "remediation-1.md"
    remediation_path.write_text(
        "# Remediation 1\nLowercase svc.name before .includes(needle).\n"
        "fix_size: small\nrequires_review_after_fix: false\n",
        encoding="utf-8",
    )
    replan_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-replan",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "2",
            "--plan-file",
            str(remediation_path),
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )
    assert replan_res["requires_review_after_fix"] is False
    assert replan_res["fix_size"] == "small"

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "fix_build"
    assert na["agent"] == "swf-executor"
    assert na["reuse_executor_agent_id"] == "exec-m2"
    assert na["requires_review_after_fix"] is False

    # Warm executor applies the targeted fix and records build -> skips review straight to test!
    (worktree / m2_module_rel).write_text(M2_MATCHER_FIXED_TS, encoding="utf-8")
    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-build",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "2",
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "test"
    assert na["agent"] == "swf-tester"

    # Real Vitest delta + baseline regression verification now passes!
    m2_vitest_pass = _run_vitest(
        worktree,
        [
            "src/tests/serviceSearchMatcher.test.ts",
            "src/tests/serviceSearchFilter.test.ts",
            "src/tests/permissions.test.ts",
        ],
    )
    assert m2_vitest_pass.returncode == 0, f"M2 fixed Vitest failed:\n{m2_vitest_pass.stdout}\n{m2_vitest_pass.stderr}"

    _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-test",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--milestone",
            "2",
            "--verdict",
            "PASS",
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
    )

    state_awaiting_pr = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert state_awaiting_pr["status"] == "awaiting_pr"

    na = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na["action"] == "pr_push_review_merge"
    assert na["agent"] == "swf-release"

    # Commit milestone feature work on the feature branch.
    _git(worktree, "add", m1_module_rel, m1_test_rel, m2_module_rel, m2_test_rel)
    _git(worktree, "commit", "-m", "feat: add service search filter and catalog matcher")
    initial_head_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()

    # ------------------------------------------------------------------
    # Step 5: Stage 4 Hook Gate + SHA Gate + 2-Round Remote Copilot Review -> Merge
    # ------------------------------------------------------------------
    # Hook MUST block `gh pr merge` before Remote Copilot review passes.
    verdict_merge_blocked = _run_hook(
        hook,
        {
            "cwd": str(worktree),
            "agentType": "swf-release",
            "toolName": "bash",
            "toolArgs": {"command": "gh pr merge 1 --squash"},
        },
        worktree=worktree,
    )
    assert verdict_merge_blocked["permissionDecision"] == "deny"

    # swf_ctl.py record-pr --merged MUST refuse mismatched --head-sha / --approved-sha (exit 2).
    sha_mismatch_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(ctl),
            "record-pr",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--head-sha",
            initial_head_sha,
            "--approved-sha",
            "0000000000000000000000000000000000000000",
            "--merged",
            "--json",
        ],
        cwd=worktree,
        env=cli_env,
        expected_rc=2,
    )
    assert sha_mismatch_res["ok"] is False
    assert any("SHA mismatch" in g for g in sha_mismatch_res["unmet_gates"])

    mock_dir = run_dir / "pr" / "mock"

    # Round 1 gate-cycle: pushes to remote.git, simulates Remote Copilot actionable thread -> exit 10.
    round1_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(pr_cli),
            "gate-cycle",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--dry-run",
            "--mock-dir",
            str(mock_dir),
            "--mock-scenario",
            "two_round",
            "--title",
            "Add service search filter validation and helper in AccessHub",
        ],
        cwd=worktree,
        env=cli_env,
        expected_rc=10,
    )
    assert round1_res["ok"] is False
    assert round1_res["stage"] == "wait-review"
    assert len(round1_res["actionable_threads"]) == 1
    thread_id = round1_res["actionable_threads"][0]["id"]
    assert thread_id == "PRRT_mock_1"
    assert Path(round1_res["round_file"]).is_file()

    # Verify branch was pushed to remote.git.
    remote_branch_ref = _run(
        ["git", "--git-dir", str(remote_git), "rev-parse", f"refs/heads/{branch}"],
        cwd=sandbox,
    ).stdout.strip()
    assert remote_branch_ref == initial_head_sha

    # Resolving thread before advancing HEAD SHA must be refused (exit 2).
    res_before_commit = _run_json_cli(
        [
            PYTHON_BIN,
            str(pr_cli),
            "resolve-threads",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--dry-run",
            "--mock-dir",
            str(mock_dir),
            "--thread-ids",
            thread_id,
        ],
        cwd=worktree,
        env=cli_env,
        expected_rc=2,
    )
    assert res_before_commit["ok"] is False

    # Apply PR review fix, run real Vitest (exit 0), commit (advances HEAD SHA), push, resolve thread.
    (worktree / m1_module_rel).write_text(M1_FILTER_TS_PR_FIXED, encoding="utf-8")
    (worktree / m1_test_rel).write_text(M1_FILTER_TEST_TS_PR_FIXED, encoding="utf-8")

    pr_fix_vitest = _run_vitest(
        worktree,
        [
            "src/tests/serviceSearchFilter.test.ts",
            "src/tests/serviceSearchMatcher.test.ts",
            "src/tests/permissions.test.ts",
        ],
    )
    assert pr_fix_vitest.returncode == 0, f"PR fix Vitest failed:\n{pr_fix_vitest.stdout}\n{pr_fix_vitest.stderr}"

    _git(worktree, "add", m1_module_rel, m1_test_rel)
    _git(worktree, "commit", "-m", "fix: sanitize control characters in search filter query")
    fix_head_sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert fix_head_sha != initial_head_sha

    _run_json_cli(
        [
            PYTHON_BIN,
            str(pr_cli),
            "push",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--dry-run",
            "--mock-dir",
            str(mock_dir),
        ],
        cwd=worktree,
        env=cli_env,
    )

    resolve_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(pr_cli),
            "resolve-threads",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--dry-run",
            "--mock-dir",
            str(mock_dir),
            "--thread-ids",
            thread_id,
        ],
        cwd=worktree,
        env=cli_env,
    )
    assert resolve_res["ok"] is True
    assert resolve_res["unresolved_threads"] == 0

    # Round 2 gate-cycle: Remote Copilot approves new HEAD SHA, CI passes, merges into remote.git main!
    round2_res = _run_json_cli(
        [
            PYTHON_BIN,
            str(pr_cli),
            "gate-cycle",
            "--repo",
            str(worktree),
            "--run-id",
            run_id,
            "--dry-run",
            "--mock-dir",
            str(mock_dir),
            "--mock-scenario",
            "two_round",
        ],
        cwd=worktree,
        env=cli_env,
        expected_rc=0,
    )
    assert round2_res["ok"] is True
    assert round2_res["merged"] is True
    assert round2_res["wait_review"]["approved_sha"] == fix_head_sha
    assert round2_res["wait_review"]["unresolved_threads"] == 0
    assert round2_res["wait_review"]["ci_passed"] is True

    # Verify bare remote main received the merged PR-fixed code.
    merged_file = _run(
        ["git", "--git-dir", str(remote_git), "show", f"main:{m1_module_rel}"],
        cwd=sandbox,
    ).stdout
    assert "\\u0000-\\u001F" in merged_file

    # Verify state.json and swf_ctl.py next-action == complete.
    final_state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert final_state["status"] == "merged"
    assert final_state["pr"]["merged"] is True
    assert final_state["pr"]["head_sha"] == fix_head_sha
    assert final_state["pr"]["approved_sha"] == fix_head_sha
    assert final_state["pr"]["unresolved_threads"] == 0
    assert final_state["pr"]["ci_passed"] is True

    na_final = _run_json_cli(
        [PYTHON_BIN, str(ctl), "next-action", "--repo", str(worktree), "--run-id", run_id, "--json"],
        cwd=worktree,
        env=cli_env,
    )
    assert na_final["action"] == "complete"

    # Verify swf_hook.py now ALLOWS merge command when all gates are green.
    verdict_merge_allowed = _run_hook(
        hook,
        {
            "cwd": str(worktree),
            "agentType": "swf-release",
            "toolName": "bash",
            "toolArgs": {"command": "gh pr merge 1 --squash"},
        },
        worktree=worktree,
    )
    assert verdict_merge_allowed["permissionDecision"] == "allow"

    # ------------------------------------------------------------------
    # Step 6: Assert reference AccessHub checkout remains untouched & unchanged
    # ------------------------------------------------------------------
    assert _git(ACCESSHUB_SRC, "status", "--porcelain").stdout.strip() == ""
    assert _git(ACCESSHUB_SRC, "branch", "--show-current").stdout.strip() == "main"
    assert _git(ACCESSHUB_SRC, "remote", "get-url", "--push", "origin", check=False).stdout.strip() == (
        accesshub_sandbox["initial_push_url"]
    )
