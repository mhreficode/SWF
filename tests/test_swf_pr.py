"""Unit and integration tests for Stage 4 PR engine (scripts/swf_pr.py)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

SWF_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SWF_ROOT / "scripts"
SCRATCH_ROOT = SWF_ROOT / ".scratch"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import swf_ctl  # noqa: E402
import swf_pr  # noqa: E402


VALID_PLAYBOOK_MD = """# Test Playbook

## Milestone 1: Foundation

### Token Budget
- `100,000` tokens

### Estimated Time
- `Build: 10m | Review & Test: 5m | Total: 15m`

### Exact Build Plan
- Create core module and export helper functions with input validation.

### Tests & Pass/Fail Criteria
- Run pytest and verify exit code 0 with all assertions green.

## Milestone 2: Integration

### Token Budget
- `110,000` tokens

### Estimated Time
- `Build: 10m | Review & Test: 5m | Total: 15m`

### Exact Build Plan
- Wire module into CLI entry point and add integration coverage.

### Tests & Pass/Fail Criteria
- Run full test suite and verify exit code 0 and clean git status.
"""


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc


@pytest.fixture()
def scratch_dir(monkeypatch: pytest.MonkeyPatch) -> Path:
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    path = SCRATCH_ROOT / f"test_swf_pr_{uuid.uuid4().hex[:10]}"
    path.mkdir(parents=True, exist_ok=True)
    bundle_root = path / "swf_bundle"
    bundle_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SWF_BUNDLE_ROOT", str(bundle_root))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _setup_repo_awaiting_pr(
    base_dir: Path,
    *,
    complete_all_milestones: bool = True,
    branch: str = "swf/issue-42",
    local_origin: bool = False,
) -> tuple[Path, str]:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@local.invalid")
    (repo / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".swf/\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")

    if local_origin:
        bare = base_dir / "local_origin.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True, text=True)
        _git(repo, "remote", "add", "origin", str(bare))
        _git(repo, "push", "-u", "origin", "main")

    # Initialize SWF run + feature branch.
    init_res, rc = swf_ctl.cmd_init(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--json", "init", "--issue", "#42", "--branch", branch, "--create-branch"]
        )
    )
    assert rc == 0
    run_id = init_res["run_id"]

    # Validate playbook.
    pb_path = repo / ".swf" / "runs" / run_id / "PLAYBOOK.md"
    pb_path.write_text(VALID_PLAYBOOK_MD, encoding="utf-8")
    val_res, rc = swf_ctl.cmd_validate_playbook(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--run-id", run_id, "--json", "validate-playbook", "--playbook", str(pb_path)]
        )
    )
    assert rc == 0 and val_res["valid"]

    # Make feature change commit on feature branch.
    (repo / "feature.py").write_text("def greet(name: str) -> str:\n    return f'hello {name}'\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "Implement milestone work")

    milestones_to_finish = [1, 2] if complete_all_milestones else [1]
    for m_id in milestones_to_finish:
        _, rc = swf_ctl.cmd_record_build(
            swf_ctl.build_parser().parse_args(
                ["--repo", str(repo), "--run-id", run_id, "record-build", "--milestone", str(m_id)]
            )
        )
        assert rc == 0
        _, rc = swf_ctl.cmd_record_review(
            swf_ctl.build_parser().parse_args(
                ["--repo", str(repo), "--run-id", run_id, "record-review", "--milestone", str(m_id), "--verdict", "PASS"]
            )
        )
        assert rc == 0
        _, rc = swf_ctl.cmd_record_test(
            swf_ctl.build_parser().parse_args(
                ["--repo", str(repo), "--run-id", run_id, "record-test", "--milestone", str(m_id), "--verdict", "PASS"]
            )
        )
        assert rc == 0

    return repo, run_id


def _run_pr_cli(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
    *,
    runner: swf_pr.CommandRunner | None = None,
    sleep_fn: Any = None,
) -> tuple[int, dict[str, Any]]:
    rc = swf_pr.main(argv, runner=runner, sleep_fn=sleep_fn)
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    return rc, payload


def test_dry_run_two_round_full_cycle(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    mock_dir = scratch_dir / "mock"

    # Round 1 via gate-cycle -> exits 10 with PRRT_mock_1 actionable comment.
    rc, res1 = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--dry-run",
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "two_round",
        ],
        capsys,
    )
    assert rc == swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS
    assert res1["stage"] == "wait-review"
    assert len(res1["actionable_threads"]) == 1
    assert res1["actionable_threads"][0]["id"] == "PRRT_mock_1"
    round1_file = Path(res1["round_file"])
    assert round1_file.is_file()
    assert (mock_dir / "remote.git").is_dir()

    # Merge before approval must be refused with exit 2.
    rc, merge_fail = _run_pr_cli(
        ["merge", "--repo", str(repo), "--run-id", run_id, "--dry-run", "--mock-dir", str(mock_dir)],
        capsys,
    )
    assert rc == swf_pr.EXIT_GATE_REFUSED
    assert merge_fail["ok"] is False

    # Resolve without advancing HEAD SHA must be refused with exit 2.
    rc, res_refused = _run_pr_cli(
        [
            "resolve-threads",
            "--repo", str(repo),
            "--run-id", run_id,
            "--dry-run",
            "--mock-dir", str(mock_dir),
            "--thread-ids", "PRRT_mock_1",
        ],
        capsys,
    )
    assert rc == swf_pr.EXIT_GATE_REFUSED
    assert "has not advanced" in res_refused["error"]

    # Apply fix, commit (advances HEAD SHA), push, and resolve thread.
    (repo / "feature.py").write_text(
        "def greet(name: str) -> str:\n    if not name.strip():\n        raise ValueError('name required')\n    return f'hello {name}'\n",
        encoding="utf-8",
    )
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-m", "Address Round 1 review comment")
    fix_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    rc, res_ok = _run_pr_cli(
        [
            "resolve-threads",
            "--repo", str(repo),
            "--run-id", run_id,
            "--dry-run",
            "--mock-dir", str(mock_dir),
            "--thread-ids", "PRRT_mock_1",
        ],
        capsys,
    )
    assert rc == 0
    assert res_ok["unresolved_threads"] == 0

    # Round 2 gate-cycle -> approves and merges into bare remote main.
    rc, res2 = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--dry-run",
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "two_round",
        ],
        capsys,
    )
    assert rc == 0
    assert res2["ok"] is True
    assert res2["merged"] is True
    assert res2["wait_review"]["approved_sha"] == fix_sha
    assert Path(res2["wait_review"]["round_file"]).name == "round-2.json"

    # Verify bare remote main genuinely received the merged commit.
    bare_show = subprocess.run(
        ["git", "--git-dir", str(mock_dir / "remote.git"), "show", "main:feature.py"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "name required" in bare_show.stdout

    # Verify state.json is merged.
    _, state = swf_ctl.load_state(repo, run_id)
    assert state["status"] == "merged"
    assert state["pr"]["merged"] is True
    assert state["pr"]["approved_sha"] == fix_sha
    assert state["pr"]["unresolved_threads"] == 0


def test_dry_run_wont_fix_allows_resolve_without_new_commit(
    scratch_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    mock_dir = scratch_dir / "mock_wf"

    rc, _ = _run_pr_cli(
        ["gate-cycle", "--repo", str(repo), "--run-id", run_id, "--mock-dir", str(mock_dir)],
        capsys,
    )
    assert rc == swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS

    rc, res = _run_pr_cli(
        [
            "resolve-threads",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(mock_dir),
            "--thread-ids", "PRRT_mock_1",
            "--reason", "wont-fix",
        ],
        capsys,
    )
    assert rc == 0
    assert res["reason"] == "wont-fix"

    rc, res2 = _run_pr_cli(
        ["gate-cycle", "--repo", str(repo), "--run-id", run_id, "--mock-dir", str(mock_dir)],
        capsys,
    )
    assert rc == 0
    assert res2["merged"] is True


def test_dry_run_clean_one_round_gate_cycle(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    mock_dir = scratch_dir / "mock_clean"

    rc, res = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "clean",
        ],
        capsys,
    )
    assert rc == 0
    assert res["merged"] is True
    assert res["wait_review"]["copilot_approved"] is True
    assert res["wait_review"]["unresolved_threads"] == 0
    _, state = swf_ctl.load_state(repo, run_id)
    assert state["status"] == "merged"


def test_dry_run_rebase_merge_method(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    mock_dir = scratch_dir / "mock_rebase"

    rc, res = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "clean",
            "--method", "rebase",
        ],
        capsys,
    )
    assert rc == 0
    assert res["merged"] is True
    assert res["merge"]["method"] == "rebase"


def test_dry_run_custom_scenario_and_local_origin_reuse(
    scratch_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir, local_origin=True)
    mock_dir = scratch_dir / "mock_custom"
    mock_dir.mkdir(parents=True, exist_ok=True)
    (mock_dir / "mock_scenario.json").write_text(
        json.dumps(
            {
                "rounds": [
                    {
                        "state": "COMMENTED",
                        "body": "BLOCKING: missing input validation",
                        "ci_passed": True,
                        "threads": [],
                    },
                    {
                        "state": "COMMENTED",
                        "body": "Looks good after validation fix.",
                        "ci_passed": True,
                        "threads": [],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    rc, r1 = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "custom",
        ],
        capsys,
    )
    assert rc == swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS
    assert r1["push"]["remote"] == "origin"

    rc, r2 = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "custom",
            "--method", "merge",
        ],
        capsys,
    )
    assert rc == 0
    assert r2["merged"] is True
    assert r2["merge"]["method"] == "merge"


def test_merge_refused_when_milestones_incomplete_or_head_drifted(
    scratch_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir, complete_all_milestones=False)
    mock_dir = scratch_dir / "mock_incomplete"

    rc, res = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(mock_dir),
            "--mock-scenario", "clean",
        ],
        capsys,
    )
    assert rc == swf_pr.EXIT_GATE_REFUSED
    assert any("done" in g for g in res["merge"]["unmet_gates"])

    # Now test HEAD drift after approval on a completed repo.
    repo2, run_id2 = _setup_repo_awaiting_pr(scratch_dir / "drift_case")
    mock_dir2 = scratch_dir / "mock_drift"
    rc, _ = _run_pr_cli(
        [
            "gate-cycle",
            "--repo", str(repo2),
            "--run-id", run_id2,
            "--mock-dir", str(mock_dir2),
            "--mock-scenario", "clean",
            "--no-merge",
        ],
        capsys,
    )
    assert rc == 0
    (repo2 / "extra.txt").write_text("unreviewed commit\n", encoding="utf-8")
    _git(repo2, "add", "extra.txt")
    _git(repo2, "commit", "-m", "Post-approval drift")

    rc, drift_res = _run_pr_cli(
        ["merge", "--repo", str(repo2), "--run-id", run_id2, "--mock-dir", str(mock_dir2)],
        capsys,
    )
    assert rc == swf_pr.EXIT_GATE_REFUSED
    assert any("differs from approved_sha" in g for g in drift_res["unmet_gates"])


def test_push_refused_on_protected_branch_and_tmp_rejected(
    scratch_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    _git(repo, "checkout", "main")
    rc, err = _run_pr_cli(
        ["push", "--repo", str(repo), "--run-id", run_id, "--mock-dir", str(scratch_dir / "m")],
        capsys,
    )
    assert rc == swf_pr.EXIT_ERROR
    assert "protected" in err["error"].lower()

    _git(repo, "checkout", "swf/issue-42")
    rc, tmp_err = _run_pr_cli(
        ["push", "--repo", str(repo), "--run-id", run_id, "--mock-dir", "/tmp/forbidden_swf_mock"],
        capsys,
    )
    assert rc == swf_pr.EXIT_ERROR
    assert "/tmp" in tmp_err["error"]


# ---------------------------------------------------------------------------
# Mocked --live tests (injectable CommandRunner, zero network calls)
# ---------------------------------------------------------------------------

def _cp(cmd: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout=stdout, stderr=stderr)


def test_live_allow_live_repo_guard_missing_and_mismatch(
    scratch_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SWF_ALLOW_LIVE_REPO", raising=False)
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/actual-repo"}))
        raise AssertionError(f"Unexpected command: {cmd}")

    # Missing --allow-live-repo fails before calling gh.
    rc, err1 = _run_pr_cli(
        ["push", "--live", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc == swf_pr.EXIT_ERROR
    assert "--allow-live-repo" in err1["error"]
    assert not any(c[0] == "gh" for c in calls)

    # Mismatched --allow-live-repo fails before git push.
    rc, err2 = _run_pr_cli(
        ["push", "--live", "--allow-live-repo", "acme/other-repo", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc == swf_pr.EXIT_ERROR
    assert "does not match" in err2["error"]
    assert not any(c[:2] == ["git", "push"] for c in calls)


def test_live_push_blocks_disabled_no_push(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:4] == ["git", "remote", "get-url", "--push"]:
            return _cp(cmd, 0, "DISABLED_NO_PUSH\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, err = _run_pr_cli(
        ["push", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc == swf_pr.EXIT_ERROR
    assert "DISABLED_NO_PUSH" in err["error"]


def test_live_open_pr_create_and_idempotent_view(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    pr_created = {"flag": False}

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:3] == ["gh", "pr", "view"]:
            if not pr_created["flag"]:
                return _cp(cmd, 1, "", "no pull requests found for branch")
            return _cp(cmd, 0, json.dumps({"number": 77, "url": "https://github.com/acme/app/pull/77", "headRefOid": head_sha}))
        if cmd[:3] == ["gh", "pr", "create"]:
            pr_created["flag"] = True
            return _cp(cmd, 0, "https://github.com/acme/app/pull/77\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    rc1, res1 = _run_pr_cli(
        ["open-pr", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc1 == 0
    assert res1["created"] is True
    assert res1["number"] == 77

    rc2, res2 = _run_pr_cli(
        ["open-pr", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc2 == 0
    assert res2["created"] is False
    assert res2["number"] == 77


def test_live_request_review_fallback_login(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    swf_ctl.cmd_record_pr(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--run-id", run_id, "record-pr", "--number", "12", "--head-sha", head_sha]
        )
    )
    attempted: list[str] = []

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:4] == ["gh", "api", "--method", "POST"]:
            reviewer_arg = cmd[-1]
            attempted.append(reviewer_arg)
            if "[bot]" in reviewer_arg:
                return _cp(cmd, 1, "", "HTTP 422: Could not resolve reviewer")
            return _cp(cmd, 0, "{}")
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, res = _run_pr_cli(
        ["request-review", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc == 0
    assert len(attempted) == 2
    assert res["reviewer"] == "copilot-pull-request-reviewer"


def _graphql_payload(
    *,
    head_sha: str,
    reviews: list[dict[str, Any]],
    threads: list[dict[str, Any]],
    ci_state: str | None = "SUCCESS",
    reviews_has_next: bool = False,
    threads_has_next: bool = False,
) -> str:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "headRefOid": head_sha,
                        "reviews": {"pageInfo": {"hasNextPage": reviews_has_next}, "nodes": reviews},
                        "reviewThreads": {"pageInfo": {"hasNextPage": threads_has_next}, "nodes": threads},
                        "commits": {
                            "nodes": [
                                {
                                    "commit": {
                                        "oid": head_sha,
                                        "statusCheckRollup": ({"state": ci_state} if ci_state else None),
                                    }
                                }
                            ]
                        },
                    }
                }
            }
        }
    )


@pytest.mark.parametrize(
    ("review_state", "review_body", "threads", "expected_rc", "expected_approved"),
    [
        (
            "COMMENTED",
            "Copilot reviewed 2 files and found no issues.",
            [],
            swf_pr.EXIT_OK,
            True,
        ),
        (
            "COMMENTED",
            "Copilot left inline suggestions.",
            [
                {
                    "id": "PRRT_live_1",
                    "isResolved": False,
                    "isOutdated": False,
                    "path": "feature.py",
                    "line": 2,
                    "comments": {
                        "pageInfo": {"hasNextPage": False},
                        "nodes": [
                            {
                                "author": {"__typename": "Bot", "login": "copilot-pull-request-reviewer"},
                                "body": "Handle empty input.",
                                "createdAt": "2026-12-17T08:00:00Z",
                            }
                        ],
                    },
                }
            ],
            swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS,
            False,
        ),
        (
            "COMMENTED",
            "CRITICAL: SQL injection vulnerability detected.",
            [],
            swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS,
            False,
        ),
        (
            "CHANGES_REQUESTED",
            "Please fix tests.",
            [],
            swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS,
            False,
        ),
    ],
)
def test_live_wait_review_states(
    scratch_dir: Path,
    capsys: pytest.CaptureFixture[str],
    review_state: str,
    review_body: str,
    threads: list[dict[str, Any]],
    expected_rc: int,
    expected_approved: bool,
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    swf_ctl.cmd_record_pr(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--run-id", run_id, "record-pr", "--number", "99", "--head-sha", head_sha]
        )
    )

    gql = _graphql_payload(
        head_sha=head_sha,
        reviews=[
            {
                "author": {"__typename": "Bot", "login": "copilot-pull-request-reviewer"},
                "state": review_state,
                "body": review_body,
                "submittedAt": "2026-12-17T08:01:00Z",
                "commit": {"oid": head_sha},
            }
        ],
        threads=threads,
        ci_state="SUCCESS",
    )

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:3] == ["gh", "api", "graphql"]:
            return _cp(cmd, 0, gql)
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, res = _run_pr_cli(
        [
            "wait-review",
            "--live",
            "--allow-live-repo", "acme/app",
            "--repo", str(repo),
            "--run-id", run_id,
            "--timeout-sec", "5",
            "--poll-sec", "1",
        ],
        capsys,
        runner=fake_runner,
        sleep_fn=lambda _s: None,
    )
    assert rc == expected_rc
    assert res["copilot_approved"] is expected_approved


def test_live_polling_resolve_threads_and_merge(scratch_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    swf_ctl.cmd_record_pr(
        swf_ctl.build_parser().parse_args(
            [
                "--repo", str(repo),
                "--run-id", run_id,
                "record-pr",
                "--number", "55",
                "--url", "https://github.com/acme/app/pull/55",
                "--head-sha", head_sha,
            ]
        )
    )

    poll_count = {"n": 0}
    sleeps: list[float] = []
    merged_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:3] == ["gh", "api", "graphql"]:
            joined = " ".join(cmd)
            if "resolveReviewThread" in joined:
                return _cp(cmd, 0, json.dumps({"data": {"resolveReviewThread": {"thread": {"id": "PRRT_1", "isResolved": True}}}}))
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                return _cp(cmd, 0, _graphql_payload(head_sha=head_sha, reviews=[], threads=[], ci_state="PENDING"))
            return _cp(
                cmd,
                0,
                _graphql_payload(
                    head_sha=head_sha,
                    reviews=[
                        {
                            "author": {"__typename": "Bot", "login": "github-copilot[bot]"},
                            "state": "APPROVED",
                            "body": "LGTM",
                            "submittedAt": "2026-12-17T08:05:00Z",
                            "commit": {"oid": head_sha},
                        }
                    ],
                    threads=[],
                    ci_state="SUCCESS",
                ),
            )
        if cmd[:3] == ["gh", "pr", "merge"]:
            merged_cmds.append(cmd)
            return _cp(cmd, 0, "Merged pull request #55\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, wait_res = _run_pr_cli(
        [
            "wait-review",
            "--live",
            "--allow-live-repo", "acme/app",
            "--repo", str(repo),
            "--run-id", run_id,
            "--timeout-sec", "30",
            "--poll-sec", "2",
        ],
        capsys,
        runner=fake_runner,
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert rc == 0
    assert wait_res["copilot_approved"] is True
    assert len(sleeps) == 1

    # Live resolve-threads with --reason wont-fix (since HEAD == review_sha here).
    rc, res_tr = _run_pr_cli(
        [
            "resolve-threads",
            "--live",
            "--allow-live-repo", "acme/app",
            "--repo", str(repo),
            "--run-id", run_id,
            "--thread-ids", "PRRT_1",
            "--reason", "wont-fix",
        ],
        capsys,
        runner=fake_runner,
    )
    assert rc == 0
    assert res_tr["unresolved_threads"] == 0

    # Live merge pins --match-head-commit to approved_sha.
    rc, m_res = _run_pr_cli(
        [
            "merge",
            "--live",
            "--allow-live-repo", "acme/app",
            "--repo", str(repo),
            "--run-id", run_id,
            "--method", "squash",
        ],
        capsys,
        runner=fake_runner,
    )
    assert rc == 0
    assert m_res["merged"] is True
    assert merged_cmds == [
        ["gh", "pr", "merge", "55", "--squash", "--match-head-commit", head_sha, "--delete-branch"]
    ]
    _, state = swf_ctl.load_state(repo, run_id)
    assert state["status"] == "merged"


def test_is_copilot_author_rejects_human_and_lookalikes() -> None:
    assert swf_pr.is_copilot_author({"__typename": "Bot", "login": "copilot-pull-request-reviewer"}) is True
    assert swf_pr.is_copilot_author({"__typename": "Bot", "login": "copilot-pull-request-reviewer[bot]"}) is True
    assert swf_pr.is_copilot_author({"__typename": "Bot", "login": "github-copilot"}) is True
    assert swf_pr.is_copilot_author({"__typename": "Bot", "login": "github-copilot[bot]"}) is True

    # Human account or substring lookalikes must be rejected.
    assert swf_pr.is_copilot_author({"__typename": "User", "login": "copilot-pull-request-reviewer"}) is False
    assert swf_pr.is_copilot_author({"__typename": "User", "login": "evil-copilot-pull-request-reviewer"}) is False
    assert swf_pr.is_copilot_author({"__typename": "Bot", "login": "evil-copilot-pull-request-reviewer"}) is False
    assert swf_pr.is_copilot_author({"login": "copilot-pull-request-reviewer"}) is False
    assert swf_pr.is_copilot_author(None) is False


@pytest.mark.parametrize("overflow_target", ["reviews", "threads", "comments"])
def test_live_wait_review_pagination_overflow_fails_closed(
    scratch_dir: Path,
    capsys: pytest.CaptureFixture[str],
    overflow_target: str,
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    swf_ctl.cmd_record_pr(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--run-id", run_id, "record-pr", "--number", "88", "--head-sha", head_sha]
        )
    )

    threads = []
    if overflow_target == "comments":
        threads = [
            {
                "id": "PRRT_pag_1",
                "isResolved": True,
                "isOutdated": False,
                "path": "feature.py",
                "line": 1,
                "comments": {
                    "pageInfo": {"hasNextPage": True},
                    "nodes": [],
                },
            }
        ]

    gql = _graphql_payload(
        head_sha=head_sha,
        reviews=[
            {
                "author": {"__typename": "Bot", "login": "copilot-pull-request-reviewer[bot]"},
                "state": "APPROVED",
                "body": "LGTM",
                "submittedAt": "2026-12-17T08:01:00Z",
                "commit": {"oid": head_sha},
            }
        ],
        threads=threads,
        ci_state="SUCCESS",
        reviews_has_next=(overflow_target == "reviews"),
        threads_has_next=(overflow_target == "threads"),
    )

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:3] == ["gh", "api", "graphql"]:
            return _cp(cmd, 0, gql)
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, res = _run_pr_cli(
        [
            "wait-review",
            "--live",
            "--allow-live-repo", "acme/app",
            "--repo", str(repo),
            "--run-id", run_id,
            "--timeout-sec", "5",
        ],
        capsys,
        runner=fake_runner,
        sleep_fn=lambda _s: None,
    )
    assert rc == swf_pr.EXIT_GATE_REFUSED
    assert res["copilot_approved"] is False
    assert res["pagination_overflow"] is True
    assert res["reason"] == "pagination_overflow_requires_manual_or_paginated_check"


def test_live_wait_review_unresolved_human_thread_blocks_approval_and_merge(
    scratch_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    swf_ctl.cmd_record_pr(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--run-id", run_id, "record-pr", "--number", "89", "--head-sha", head_sha]
        )
    )

    gql = _graphql_payload(
        head_sha=head_sha,
        reviews=[
            {
                "author": {"__typename": "Bot", "login": "copilot-pull-request-reviewer[bot]"},
                "state": "APPROVED",
                "body": "Looks good.",
                "submittedAt": "2026-12-17T08:01:00Z",
                "commit": {"oid": head_sha},
            }
        ],
        threads=[
            {
                "id": "PRRT_human_1",
                "isResolved": False,
                "isOutdated": False,
                "path": "feature.py",
                "line": 1,
                "comments": {
                    "pageInfo": {"hasNextPage": False},
                    "nodes": [
                        {
                            "author": {"__typename": "User", "login": "alice"},
                            "body": "Please rename this helper before merging.",
                            "createdAt": "2026-12-17T08:02:00Z",
                        }
                    ],
                },
            }
        ],
        ci_state="SUCCESS",
    )

    def fake_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:3] == ["gh", "api", "graphql"]:
            return _cp(cmd, 0, gql)
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, res = _run_pr_cli(
        [
            "wait-review",
            "--live",
            "--allow-live-repo", "acme/app",
            "--repo", str(repo),
            "--run-id", run_id,
            "--timeout-sec", "5",
        ],
        capsys,
        runner=fake_runner,
        sleep_fn=lambda _s: None,
    )
    assert rc == swf_pr.EXIT_ACTIONABLE_REVIEW_COMMENTS
    assert res["copilot_approved"] is False
    assert res["unresolved_threads"] == 1
    assert res["actionable_threads"][0]["id"] == "PRRT_human_1"
    assert res["actionable_threads"][0]["is_copilot_thread"] is False

    # Merge must also be refused.
    rc_merge, merge_res = _run_pr_cli(
        ["merge", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fake_runner,
    )
    assert rc_merge == swf_pr.EXIT_GATE_REFUSED
    assert merge_res["ok"] is False


def test_dry_run_rejects_outside_workspace_origin_and_malformed_json(
    scratch_dir: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir, local_origin=True)
    # Restrict allowed workspace to repo only so sibling local_origin.git is outside.
    monkeypatch.setenv("SWF_ALLOWED_ROOT", str(repo))

    rc, err = _run_pr_cli(
        ["push", "--repo", str(repo), "--run-id", run_id, "--mock-dir", str(repo / ".swf" / "mock")],
        capsys,
    )
    assert rc == swf_pr.EXIT_ERROR
    assert "outside allowed workspace" in err["error"]

    # Reset SWF_ALLOWED_ROOT and test malformed custom scenario JSON -> clean JSON error, exit 1.
    monkeypatch.delenv("SWF_ALLOWED_ROOT", raising=False)
    bad_mock = scratch_dir / "bad_mock"
    bad_mock.mkdir(parents=True, exist_ok=True)
    (bad_mock / "mock_scenario.json").write_text("{not valid json", encoding="utf-8")
    rc2, err2 = _run_pr_cli(
        [
            "wait-review",
            "--repo", str(repo),
            "--run-id", run_id,
            "--mock-dir", str(bad_mock),
            "--mock-scenario", "custom",
        ],
        capsys,
    )
    assert rc2 == swf_pr.EXIT_ERROR
    assert err2["ok"] is False
    assert "Failed to parse JSON" in err2["error"]

    # Test malformed gh pr view stdout -> clean JSON error, exit 1.
    def bad_gh_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 0, "not-json-output")
        raise AssertionError(f"Unexpected command: {cmd}")

    rc3, err3 = _run_pr_cli(
        ["open-pr", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=bad_gh_runner,
    )
    assert rc3 == swf_pr.EXIT_ERROR
    assert err3["ok"] is False
    assert "Failed to parse JSON" in err3["error"]


def test_live_request_review_falls_back_to_gh_pr_edit_copilot(
    scratch_dir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, run_id = _setup_repo_awaiting_pr(scratch_dir)
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    swf_ctl.cmd_record_pr(
        swf_ctl.build_parser().parse_args(
            ["--repo", str(repo), "--run-id", run_id, "record-pr", "--number", "42", "--head-sha", head_sha]
        )
    )
    seen_edit: list[list[str]] = []

    def fallback_runner(cmd: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "rev-parse"]:
            return swf_pr.default_runner(cmd, cwd, env)
        if cmd[:3] == ["gh", "repo", "view"]:
            return _cp(cmd, 0, json.dumps({"nameWithOwner": "acme/app"}))
        if cmd[:2] == ["gh", "api"]:
            return _cp(cmd, 1, "", "HTTP 422: Reviews may only be requested from collaborators")
        if cmd[:3] == ["gh", "pr", "edit"]:
            seen_edit.append(cmd)
            return _cp(cmd, 0, "https://github.com/acme/app/pull/42\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    rc, res = _run_pr_cli(
        ["request-review", "--live", "--allow-live-repo", "acme/app", "--repo", str(repo), "--run-id", run_id],
        capsys,
        runner=fallback_runner,
    )
    assert rc == swf_pr.EXIT_OK
    assert res["ok"] is True
    assert res["reviewer"] == "@copilot"
    assert seen_edit == [["gh", "pr", "edit", "42", "--add-reviewer", "@copilot"]]

