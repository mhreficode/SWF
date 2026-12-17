"""Unit tests for SWF control plane (scripts/swf_ctl.py)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

SWF_ROOT = Path(__file__).resolve().parent.parent
SWF_CTL = SWF_ROOT / "scripts" / "swf_ctl.py"
BUILD_PLAYBOOK = SWF_ROOT / "docs" / "BUILD_PLAYBOOK.md"
SCRATCH_PARENT = SWF_ROOT / ".scratch" / "test_swf_ctl"
SCRATCH_ROOT = SCRATCH_PARENT / f"pid_{os.getpid()}"
TEST_BUNDLE_ROOT = SCRATCH_ROOT / "bundle_root"
PYTHON_BIN = sys.executable


def run_ctl(
    *args: str,
    cwd: Path | None = None,
    env_override: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("SWF_TARGET_REPO", None)
    env["SWF_BUNDLE_ROOT"] = str(TEST_BUNDLE_ROOT)
    if env_override:
        for key, value in env_override.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
    return subprocess.run(
        [PYTHON_BIN, str(SWF_CTL), *args],
        cwd=str(cwd or SWF_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def make_md_playbook(
    milestones: list[dict[str, Any]],
    *,
    tests_heading: str = "Tests & Pass/Fail Criteria",
) -> str:
    lines = ["# Sample Playbook", ""]
    for m in milestones:
        lines.append(f"## Milestone {m['id']}: {m['title']}")
        lines.append("")
        lines.append("### Token Budget")
        lines.append(str(m.get("token_budget", "- `100,000` tokens")))
        lines.append("")
        lines.append("### Estimated Time")
        lines.append(str(m.get("estimated_time", "- `Build: 10m | Review & Test: 5m | Total: 15m`")))
        lines.append("")
        lines.append("### Exact Build Plan")
        lines.append(str(m.get("exact_build_plan", "Implement the module cleanly with full error handling and unit coverage.")))
        lines.append("")
        lines.append(f"### {tests_heading}")
        lines.append(str(m.get("tests_and_criteria", "Run pytest suite and assert exit code 0 with all assertions green.")))
        lines.append("")
    return "\n".join(lines)


def two_milestone_md() -> str:
    return make_md_playbook(
        [
            {
                "id": 1,
                "title": "Core Module",
                "token_budget": "- `110,000` tokens",
                "estimated_time": "- `Build: 12m | Review & Test: 6m | Total: 18m`",
                "exact_build_plan": "Create core data structures, serializer, and CLI entry points in src/core.py.",
                "tests_and_criteria": "Run pytest tests/test_core.py and verify exit code 0 with all edge cases passing.",
            },
            {
                "id": 2,
                "title": "Integration Layer",
                "token_budget": "- `140K` tokens",
                "estimated_time": "- `20 min`",
                "exact_build_plan": "Wire core module into service handler and add configuration validation.",
                "tests_and_criteria": "Run pytest tests/test_integration.py and verify exit code 0 and clean state.",
            },
        ]
    )


@pytest.fixture(scope="session", autouse=True)
def cleanup_scratch_root():
    """Remove this session's scratch test directory (and parent if empty) after tests complete."""
    yield
    shutil.rmtree(SCRATCH_ROOT, ignore_errors=True)
    try:
        SCRATCH_PARENT.rmdir()
    except OSError:
        pass


@pytest.fixture()
def work_repo():
    """Create an isolated workspace and SWF_BUNDLE_ROOT under .scratch/test_swf_ctl/."""
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(TEST_BUNDLE_ROOT, ignore_errors=True)
    TEST_BUNDLE_ROOT.mkdir(parents=True, exist_ok=True)

    repo_dir = Path(tempfile.mkdtemp(prefix="repo_", dir=str(SCRATCH_ROOT)))
    try:
        yield repo_dir
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)
        shutil.rmtree(TEST_BUNDLE_ROOT, ignore_errors=True)


def load_run_state(repo_dir: Path) -> dict[str, Any]:
    run_id = (repo_dir / ".swf" / "current_run").read_text(encoding="utf-8").strip()
    state_file = repo_dir / ".swf" / "runs" / run_id / "state.json"
    return json.loads(state_file.read_text(encoding="utf-8"))


def test_init_creates_state_dirs_and_target_pointer(work_repo: Path) -> None:
    res = run_ctl(
        "init",
        "--repo",
        str(work_repo),
        "--issue",
        "#42",
        "--target-minutes",
        "45",
        "--max-fix-attempts",
        "3",
        "--json",
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["ok"] is True
    assert data["branch"] == "swf/issue-42"
    assert data["status"] == "planning"
    assert data["run_id"].endswith("-issue-42")

    run_dir = work_repo / ".swf" / "runs" / data["run_id"]
    assert (work_repo / ".swf" / "current_run").read_text(encoding="utf-8").strip() == data["run_id"]
    assert (run_dir / "state.json").is_file()
    assert (run_dir / "milestones").is_dir()
    assert (run_dir / "pr").is_dir()

    state = load_run_state(work_repo)
    assert state["schema_version"] == "1.0"
    assert state["issue_ref"] == "#42"
    assert state["target_minutes"] == 45
    assert state["max_fix_attempts"] == 3
    assert state["playbook_valid"] is False
    assert state["pr"]["branch"] == "swf/issue-42"

    pointer = TEST_BUNDLE_ROOT / ".swf" / "current_target.json"
    assert pointer.is_file()
    pointer_data = json.loads(pointer.read_text(encoding="utf-8"))
    assert pointer_data["repo_root"] == str(work_repo.resolve())
    assert pointer_data["run_id"] == data["run_id"]
    assert (work_repo / ".swf" / ".state.lock").is_file()


def test_init_create_branch_in_git_repo_and_refuses_protected(work_repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(work_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(work_repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(work_repo), check=True)
    (work_repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(work_repo), check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(work_repo), check=True, capture_output=True)

    for protected in ("main", "master"):
        bad = run_ctl(
            "init",
            "--repo",
            str(work_repo),
            "--issue",
            "Bad branch",
            "--branch",
            protected,
            "--create-branch",
            "--json",
        )
        assert bad.returncode != 0
        assert protected in bad.stdout

    ok = run_ctl(
        "init",
        "--repo",
        str(work_repo),
        "--issue",
        "Add feature toggle",
        "--create-branch",
        "--json",
    )
    assert ok.returncode == 0, ok.stderr
    branch = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert branch == "swf/add-feature-toggle"


def test_repo_resolution_env_and_current_target_pointer(work_repo: Path) -> None:
    init_res = run_ctl("init", "--repo", str(work_repo), "--issue", "#77", "--json")
    assert init_res.returncode == 0
    run_id = json.loads(init_res.stdout)["run_id"]

    # From SWF_ROOT without --repo, resolves via current_target.json.
    st_pointer = run_ctl("status", "--json", cwd=SWF_ROOT)
    assert st_pointer.returncode == 0, st_pointer.stderr
    assert json.loads(st_pointer.stdout)["run_id"] == run_id

    # $SWF_TARGET_REPO overrides current_target.json.
    other_repo = Path(tempfile.mkdtemp(prefix="other_", dir=str(SCRATCH_ROOT)))
    try:
        init_other = run_ctl("init", "--repo", str(other_repo), "--issue", "#88", "--json")
        assert init_other.returncode == 0
        other_run_id = json.loads(init_other.stdout)["run_id"]

        st_env = run_ctl(
            "status",
            "--json",
            cwd=SWF_ROOT,
            env_override={"SWF_TARGET_REPO": str(work_repo)},
        )
        assert st_env.returncode == 0
        assert json.loads(st_env.stdout)["run_id"] == run_id

        st_default = run_ctl("status", "--json", cwd=SWF_ROOT)
        assert st_default.returncode == 0
        assert json.loads(st_default.stdout)["run_id"] == other_run_id
    finally:
        shutil.rmtree(other_repo, ignore_errors=True)


def test_validate_playbook_standalone_build_playbook() -> None:
    res = run_ctl("validate-playbook", "--playbook", str(BUILD_PLAYBOOK), "--standalone", "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    assert data["valid"] is True
    assert data["standalone"] is True
    assert data["format"] == "markdown"
    assert data["milestone_count"] == 4
    assert data["estimated_total_minutes"] == 95
    assert [m["token_budget"] for m in data["milestones"]] == [125000, 115000, 145000, 130000]
    assert [m["build_minutes"] for m in data["milestones"]] == [15, 13, 20, 15]
    assert [m["test_minutes"] for m in data["milestones"]] == [7, 7, 8, 10]


def test_validate_playbook_markdown_variants(work_repo: Path) -> None:
    pb = work_repo / "pb.md"
    pb.write_text(
        make_md_playbook(
            [
                {
                    "id": 1,
                    "title": "First",
                    "token_budget": "150k",
                    "estimated_time": "1.5h",
                },
                {
                    "id": 2,
                    "title": "Second",
                    "token_budget": "80,500 tokens",
                    "estimated_time": "45m",
                },
            ],
            tests_heading="Post-Milestone Tests",
        ),
        encoding="utf-8",
    )
    res = run_ctl("validate-playbook", "--playbook", str(pb), "--standalone", "--json")
    assert res.returncode == 0, res.stdout
    data = json.loads(res.stdout)
    assert data["valid"] is True
    assert data["estimated_total_minutes"] == 135
    assert data["milestones"][0]["token_budget"] == 150000
    assert data["milestones"][0]["estimated_minutes"] == 90
    assert data["milestones"][1]["token_budget"] == 80500
    assert data["milestones"][1]["estimated_minutes"] == 45


def test_validate_playbook_json_run_bound(work_repo: Path) -> None:
    init_res = run_ctl("init", "--repo", str(work_repo), "--issue", "#12", "--target-minutes", "50", "--json")
    assert init_res.returncode == 0
    run_id = json.loads(init_res.stdout)["run_id"]

    pb_json = work_repo / "playbook.json"
    pb_json.write_text(
        json.dumps(
            {
                "milestones": [
                    {
                        "id": 1,
                        "title": "Schema & Storage",
                        "estimated_minutes": 20,
                        "build_minutes": 14,
                        "test_minutes": 6,
                        "token_budget": "120K",
                        "exact_build_plan": "Implement schema definitions and atomic persistence helpers.",
                        "tests_and_criteria": "Run pytest tests/test_storage.py and assert zero failures.",
                    },
                    {
                        "id": 2,
                        "title": "API Endpoints",
                        "estimated_minutes": 25,
                        "token_budget": 150000,
                        "exact_build_plan": "Expose REST handlers backed by the persistence layer.",
                        "post_milestone_tests": "Run pytest tests/test_api.py and confirm HTTP 200 responses.",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    res = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb_json), "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    assert data["valid"] is True
    assert data["estimated_total_minutes"] == 45
    assert data["status"] == "in_progress"
    assert data["current_milestone"] == 1

    run_dir = work_repo / ".swf" / "runs" / run_id
    assert (run_dir / "PLAYBOOK.md").is_file()
    assert (run_dir / "playbook.json").is_file()

    state = load_run_state(work_repo)
    assert state["playbook_valid"] is True
    assert state["milestones"][0]["phase"] == "build"
    assert state["milestones"][1]["phase"] == "pending"


def test_validate_playbook_milestone_count_bounds_and_allow_large(work_repo: Path) -> None:
    def write_n(n: int) -> Path:
        p = work_repo / f"pb_{n}.md"
        items = [{"id": i, "title": f"Step {i}"} for i in range(1, n + 1)]
        p.write_text(make_md_playbook(items), encoding="utf-8")
        return p

    # 0 milestones always rejected even with --allow-large.
    p0 = write_n(0)
    assert run_ctl("validate-playbook", "--playbook", str(p0), "--standalone", "--allow-large", "--json").returncode == 1

    # 1 milestone rejected by default, accepted with --allow-large.
    p1 = write_n(1)
    assert run_ctl("validate-playbook", "--playbook", str(p1), "--standalone", "--json").returncode == 1
    assert run_ctl("validate-playbook", "--playbook", str(p1), "--standalone", "--allow-large", "--json").returncode == 0

    # 9 milestones rejected by default, accepted with --allow-large.
    p9 = write_n(9)
    assert run_ctl("validate-playbook", "--playbook", str(p9), "--standalone", "--json").returncode == 1
    assert run_ctl("validate-playbook", "--playbook", str(p9), "--standalone", "--allow-large", "--json").returncode == 0

    # 21 milestones rejected even with --allow-large.
    p21 = write_n(21)
    assert run_ctl("validate-playbook", "--playbook", str(p21), "--standalone", "--allow-large", "--json").returncode == 1


def test_validate_playbook_rejects_missing_or_short_sections(work_repo: Path) -> None:
    pb = work_repo / "short.md"
    pb.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "Short Plan", "exact_build_plan": "too short"},
                {"id": 2, "title": "Short Tests", "tests_and_criteria": "none"},
            ]
        ),
        encoding="utf-8",
    )
    res = run_ctl("validate-playbook", "--playbook", str(pb), "--standalone", "--json")
    assert res.returncode == 1
    data = json.loads(res.stdout)
    assert data["valid"] is False
    assert any("Exact Build Plan" in e for e in data["errors"])
    assert any("Tests & Pass/Fail Criteria" in e for e in data["errors"])


def test_validate_playbook_rejects_token_budget_over_200k_and_nonpositive(work_repo: Path) -> None:
    pb = work_repo / "tokens.md"
    pb.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "Too Huge", "token_budget": "- `250,000` tokens"},
                {"id": 2, "title": "Zero Budget", "token_budget": "- `0` tokens"},
            ]
        ),
        encoding="utf-8",
    )
    res = run_ctl("validate-playbook", "--playbook", str(pb), "--standalone", "--json")
    assert res.returncode == 1
    data = json.loads(res.stdout)
    assert any("200000" in e for e in data["errors"])
    assert any("positive integer" in e for e in data["errors"])

    pb_boundary = work_repo / "tokens_ok.md"
    pb_boundary.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "At Ceiling", "token_budget": "200K"},
                {"id": 2, "title": "Under Ceiling", "token_budget": "199,999"},
            ]
        ),
        encoding="utf-8",
    )
    assert run_ctl("validate-playbook", "--playbook", str(pb_boundary), "--standalone", "--json").returncode == 0


def test_validate_playbook_rejects_timeline_overflow_and_nonpositive_time(work_repo: Path) -> None:
    pb = work_repo / "overflow.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")  # 18 + 20 = 38m

    res = run_ctl(
        "validate-playbook",
        "--playbook",
        str(pb),
        "--target-minutes",
        "30",
        "--standalone",
        "--json",
    )
    assert res.returncode == 1
    data = json.loads(res.stdout)
    assert any("38" in e and "30" in e for e in data["errors"])

    # Also test state target_minutes enforcement in run-bound mode.
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#99", "--target-minutes", "35", "--json").returncode == 0
    res_bound = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json")
    assert res_bound.returncode == 1
    assert load_run_state(work_repo)["playbook_valid"] is False

    # Non-positive time rejected.
    pb_zero = work_repo / "zero_time.md"
    pb_zero.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "Zero", "estimated_time": "0m"},
                {"id": 2, "title": "Neg", "estimated_time": "-10m"},
            ]
        ),
        encoding="utf-8",
    )
    assert run_ctl("validate-playbook", "--playbook", str(pb_zero), "--standalone", "--json").returncode == 1


def test_next_action_planning_before_validation(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#5", "--json").returncode == 0
    na = run_ctl("next-action", "--repo", str(work_repo), "--json")
    assert na.returncode == 0
    data = json.loads(na.stdout)
    assert data["action"] == "plan"
    assert data["agent"] == "swf-planner"
    assert data["phase"] == "planning"


def test_happy_path_full_two_milestone_lifecycle(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#101", "--target-minutes", "40", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    # Milestone 1: build -> review (PASS) -> test (PASS)
    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"], na["milestone"]) == ("build", "swf-executor", 1)

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"], na["milestone"]) == ("review", "swf-reviewer", 1)

    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0
    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"], na["milestone"]) == ("test", "swf-tester", 1)

    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0

    # Milestone 2: build -> review (APPROVE) -> test (PASS)
    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"], na["milestone"]) == ("build", "swf-executor", 2)

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "2", "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "2", "--verdict", "APPROVE", "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "2", "--verdict", "PASS", "--json").returncode == 0

    state = load_run_state(work_repo)
    assert state["status"] == "awaiting_pr"
    assert all(m["phase"] == "done" for m in state["milestones"])

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"]) == ("pr_push_review_merge", "swf-release")

    pr_res = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--number",
        "14",
        "--url",
        "https://example.test/pull/14",
        "--head-sha",
        "abc1234",
        "--approved-sha",
        "abc1234",
        "--review-requested",
        "--copilot-approved",
        "--unresolved-threads",
        "0",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert pr_res.returncode == 0, pr_res.stdout
    assert load_run_state(work_repo)["status"] == "merged"

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"]) == ("complete", None)


def test_review_reject_loop_returns_to_build(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#201", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    rej = run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "REJECT", "--notes", "fix lint", "--json")
    assert rej.returncode == 0
    rej_data = json.loads(rej.stdout)
    assert rej_data["phase"] == "build"
    assert rej_data["fix_attempts"] == 1

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"], na["fix_attempts"]) == ("build", "swf-executor", 1)

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "APPROVE", "--json").returncode == 0
    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na["action"] == "test"


def test_review_reject_exceeding_max_fix_attempts_halts(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#202", "--max-fix-attempts", "2", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    for attempt in (1, 2):
        assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
        r = run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "REJECT", "--json")
        assert r.returncode == 0
        assert json.loads(r.stdout)["fix_attempts"] == attempt

    # 3rd reject exceeds max_fix_attempts=2 -> halt with exit code 2.
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    halt = run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "REJECT", "--json")
    assert halt.returncode == 2
    halt_data = json.loads(halt.stdout)
    assert halt_data["status"] == "halted"
    assert halt_data["phase"] == "halted"
    assert halt_data["halt_reason"]

    na = run_ctl("next-action", "--repo", str(work_repo), "--json")
    assert na.returncode == 2
    na_data = json.loads(na.stdout)
    assert na_data["action"] == "halt_escalate"
    assert na_data["agent"] is None


def test_test_fail_default_skips_review_after_fix(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#301", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0

    fail = run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--notes", "assertion failed", "--json")
    assert fail.returncode == 0
    assert json.loads(fail.stdout)["phase"] == "replan"

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"]) == ("replan", "swf-planner")

    replan = run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--notes", "patch bug", "--json")
    assert replan.returncode == 0
    replan_data = json.loads(replan.stdout)
    assert replan_data["phase"] == "fix_build"
    assert replan_data["requires_review_after_fix"] is False

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"]) == ("fix_build", "swf-executor")

    # record-build from fix_build skips review and goes straight to test!
    fix_build = run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json")
    assert fix_build.returncode == 0
    assert json.loads(fix_build.stdout)["phase"] == "test"

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"]) == ("test", "swf-tester")

    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0
    assert load_run_state(work_repo)["current_milestone"] == 2


def test_test_fail_opt_in_requires_review_after_fix(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#302", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--json").returncode == 0

    plan_file = work_repo / "remediation.md"
    plan_file.write_text("Refactor auth flow carefully.\n", encoding="utf-8")
    replan = run_ctl(
        "record-replan",
        "--repo",
        str(work_repo),
        "--milestone",
        "1",
        "--plan-file",
        str(plan_file),
        "--requires-review-after-fix",
        "--json",
    )
    assert replan.returncode == 0
    assert json.loads(replan.stdout)["requires_review_after_fix"] is True

    # fix_build -> record-build MUST route to review when requires_review_after_fix is True.
    fix_build = run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json")
    assert fix_build.returncode == 0
    assert json.loads(fix_build.stdout)["phase"] == "review"

    na = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert (na["action"], na["agent"], na["requires_review_after_fix"]) == ("review", "swf-reviewer", True)

    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "APPROVE", "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0
    state = load_run_state(work_repo)
    assert state["milestones"][0]["phase"] == "done"
    assert len(state["milestones"][0]["remediation_plans"]) == 1
    assert state["milestones"][0]["remediation_plans"][0]["plan_file"] == str(plan_file.resolve())


def test_test_fail_exceeding_max_fix_attempts_halts(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#303", "--max-fix-attempts", "2", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0

    for _ in range(2):
        assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--json").returncode == 0
        assert run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--no-requires-review-after-fix", "--json").returncode == 0
        assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0

    # 3rd failure exceeds max_fix_attempts=2 -> halt with exit code 2.
    halt = run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--json")
    assert halt.returncode == 2
    assert json.loads(halt.stdout)["status"] == "halted"

    # Subsequent mutations are blocked while halted.
    blocked = run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--json")
    assert blocked.returncode == 2


def test_pr_merge_gates_enforce_all_conditions(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#401", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    # Gate 1: Milestones not yet done.
    early = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--copilot-approved",
        "--unresolved-threads",
        "0",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert early.returncode == 2
    assert any("milestones" in g for g in json.loads(early.stdout)["unmet_gates"])

    # Finish both milestones.
    for m_id in ("1", "2"):
        assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", m_id, "--json").returncode == 0
        assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0
        assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0

    # Gate 2: Missing approval.
    assert run_ctl("record-pr", "--repo", str(work_repo), "--number", "7", "--ci-passed", "--unresolved-threads", "0", "--json").returncode == 0
    no_app = run_ctl("record-pr", "--repo", str(work_repo), "--merged", "--json")
    assert no_app.returncode == 2
    assert any("copilot_approved" in g for g in json.loads(no_app.stdout)["unmet_gates"])

    # Gate 3: Unresolved threads > 0.
    assert run_ctl("record-pr", "--repo", str(work_repo), "--copilot-approved", "--unresolved-threads", "2", "--json").returncode == 0
    with_threads = run_ctl("record-pr", "--repo", str(work_repo), "--merged", "--json")
    assert with_threads.returncode == 2
    assert any("unresolved_threads" in g for g in json.loads(with_threads.stdout)["unmet_gates"])

    # Gate 4: CI failed.
    assert run_ctl("record-pr", "--repo", str(work_repo), "--unresolved-threads", "0", "--ci-failed", "--json").returncode == 0
    ci_fail = run_ctl("record-pr", "--repo", str(work_repo), "--merged", "--json")
    assert ci_fail.returncode == 2
    assert any("ci_passed" in g for g in json.loads(ci_fail.stdout)["unmet_gates"])

    # Gate 5: Missing head_sha / approved_sha.
    no_sha = run_ctl("record-pr", "--repo", str(work_repo), "--ci-passed", "--merged", "--json")
    assert no_sha.returncode == 2
    assert any("head_sha" in g and "approved_sha" in g for g in json.loads(no_sha.stdout)["unmet_gates"])

    # All gates pass -> merge succeeds.
    merged = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--head-sha",
        "deadbeef",
        "--approved-sha",
        "deadbeef",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert merged.returncode == 0
    data = json.loads(merged.stdout)
    assert data["status"] == "merged"
    assert data["pr"]["merged"] is True


def test_pr_review_rounds_and_changes_requested(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#402", "--json").returncode == 0
    assert run_ctl("record-pr", "--repo", str(work_repo), "--number", "9", "--review-requested", "--json").returncode == 0
    r1 = json.loads(
        run_ctl("record-pr", "--repo", str(work_repo), "--copilot-changes-requested", "--unresolved-threads", "3", "--json").stdout
    )
    assert r1["pr"]["review_rounds"] == 1
    assert r1["pr"]["copilot_approved"] is False
    assert r1["pr"]["unresolved_threads"] == 3

    r2 = json.loads(
        run_ctl("record-pr", "--repo", str(work_repo), "--copilot-approved", "--unresolved-threads", "0", "--json").stdout
    )
    assert r2["pr"]["review_rounds"] == 2
    assert r2["pr"]["copilot_approved"] is True
    assert r2["pr"]["unresolved_threads"] == 0


def test_invalid_phase_transitions_and_wrong_milestone_rejected(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#501", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    # Currently M1 is in 'build'.
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 1
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 1
    assert run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 1
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "2", "--json").returncode == 1


def test_status_concise_under_4kb_and_artifacts_recorded(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#601", "--json").returncode == 0
    verbose_plan = "Build detailed component step. " * 200
    pb = work_repo / "verbose.md"
    pb.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "Verbose One", "exact_build_plan": verbose_plan},
                {"id": 2, "title": "Verbose Two", "exact_build_plan": verbose_plan},
            ]
        ),
        encoding="utf-8",
    )
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    b_file = work_repo / "build_summary.md"
    r_file = work_repo / "review_report.md"
    t_file = work_repo / "test_report.md"
    for f in (b_file, r_file, t_file):
        f.write_text("ok\n", encoding="utf-8")

    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--summary-file", str(b_file), "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--report-file", str(r_file), "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--report-file", str(t_file), "--json").returncode == 0

    state = load_run_state(work_repo)
    arts = state["milestones"][0]["artifacts"]
    assert arts["build_summary"] == str(b_file.resolve())
    assert arts["review_report"] == str(r_file.resolve())
    assert arts["test_report"] == str(t_file.resolve())

    st_json = run_ctl("status", "--repo", str(work_repo), "--json")
    assert st_json.returncode == 0
    assert len(st_json.stdout.encode("utf-8")) < 4096

    st_human = run_ctl("status", "--repo", str(work_repo))
    assert st_human.returncode == 0
    assert len(st_human.stdout.encode("utf-8")) < 4096
    assert "Verbose One" in st_human.stdout


def test_global_flags_work_before_and_after_subcommand(work_repo: Path) -> None:
    res = run_ctl("--repo", str(work_repo), "--json", "init", "--issue", "#701")
    assert res.returncode == 0, res.stderr
    run_id = json.loads(res.stdout)["run_id"]

    st = run_ctl("--repo", str(work_repo), "--run-id", run_id, "--json", "status")
    assert st.returncode == 0, st.stderr
    assert json.loads(st.stdout)["run_id"] == run_id


def test_replan_revalidation_preserves_state_and_allows_appended_milestone(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#801", "--target-minutes", "90", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    # Complete Milestone 1 with artifacts recorded.
    b1 = work_repo / "m1_build.md"
    r1 = work_repo / "m1_review.md"
    t1 = work_repo / "m1_test.md"
    for f in (b1, r1, t1):
        f.write_text("evidence\n", encoding="utf-8")
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--summary-file", str(b1), "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--report-file", str(r1), "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--report-file", str(t1), "--json").returncode == 0

    # Mid-flight in M2 'build' phase: validate-playbook must be refused (exit 2).
    mid_refused = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json")
    assert mid_refused.returncode == 2

    # Advance M2 to test FAIL -> replan phase (fix_attempts=1).
    b2 = work_repo / "m2_build.md"
    b2.write_text("m2 build\n", encoding="utf-8")
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "2", "--summary-file", str(b2), "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "2", "--verdict", "PASS", "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "2", "--verdict", "FAIL", "--json").returncode == 0

    # Deleting done milestone 1 during replan must be refused (exit 2).
    pb_drop_done = work_repo / "pb_drop_done.md"
    pb_drop_done.write_text(
        make_md_playbook(
            [
                {"id": 2, "title": "Integration Layer v2"},
                {"id": 3, "title": "Follow-up Hardening"},
            ]
        ),
        encoding="utf-8",
    )
    drop_done_res = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb_drop_done), "--json")
    assert drop_done_res.returncode == 2

    # Deleting current_milestone 2 during replan must be refused (exit 2).
    pb_drop_active = work_repo / "pb_drop_active.md"
    pb_drop_active.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "Core Module"},
                {"id": 3, "title": "Replacement Step"},
            ]
        ),
        encoding="utf-8",
    )
    drop_active_res = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb_drop_active), "--json")
    assert drop_active_res.returncode == 2

    # Valid replan update: update M2 plan/budget + append M3 after current_milestone.
    pb_updated = work_repo / "pb_updated.md"
    pb_updated.write_text(
        make_md_playbook(
            [
                {
                    "id": 1,
                    "title": "Core Module (unchanged)",
                    "token_budget": "- `110,000` tokens",
                    "estimated_time": "- `18m`",
                },
                {
                    "id": 2,
                    "title": "Integration Layer (remediated)",
                    "token_budget": "- `130,000` tokens",
                    "estimated_time": "- `25m`",
                    "exact_build_plan": "Fix integration timeout handling and add deterministic retry backoff.",
                },
                {
                    "id": 3,
                    "title": "Post-Fix Verification",
                    "token_budget": "- `90,000` tokens",
                    "estimated_time": "- `15m`",
                    "exact_build_plan": "Add end-to-end stress test covering timeout recovery paths.",
                },
            ]
        ),
        encoding="utf-8",
    )
    upd = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb_updated), "--json")
    assert upd.returncode == 0, upd.stdout + upd.stderr
    upd_data = json.loads(upd.stdout)
    assert upd_data["replan_update"] is True
    assert upd_data["current_milestone"] == 2

    state = load_run_state(work_repo)
    assert state["current_milestone"] == 2
    assert len(state["milestones"]) == 3
    m1, m2, m3 = state["milestones"]
    assert m1["phase"] == "done"
    assert m1["artifacts"]["build_summary"] == str(b1.resolve())
    assert m1["artifacts"]["review_report"] == str(r1.resolve())
    assert m1["artifacts"]["test_report"] == str(t1.resolve())
    assert m2["phase"] == "replan"
    assert m2["fix_attempts"] == 1
    assert m2["title"] == "Integration Layer (remediated)"
    assert m2["token_budget"] == 130000
    assert m2["artifacts"]["build_summary"] == str(b2.resolve())
    assert m3["phase"] == "pending"
    assert m3["fix_attempts"] == 0


def test_validate_playbook_refused_after_merged(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#802", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    for m_id in ("1", "2"):
        assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", m_id, "--json").returncode == 0
        assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0
        assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0

    assert (
        run_ctl(
            "record-pr",
            "--repo",
            str(work_repo),
            "--head-sha",
            "cafebabe",
            "--approved-sha",
            "cafebabe",
            "--copilot-approved",
            "--unresolved-threads",
            "0",
            "--ci-passed",
            "--merged",
            "--json",
        ).returncode
        == 0
    )

    refused = run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json")
    assert refused.returncode == 2
    assert "merged" in refused.stdout.lower()


def test_run_id_traversal_and_invalid_values_rejected(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#803", "--json").returncode == 0

    for bad_id in ("../../../tmp/x", "../escape", "foo/bar", "bad..id", "-leading", "has space", ""):
        res = run_ctl("status", "--repo", str(work_repo), f"--run-id={bad_id}", "--json")
        assert res.returncode == 1, f"expected exit 1 for {bad_id!r}, got {res.returncode}: {res.stderr}"
        assert "Invalid run_id" in res.stdout

    # Also validate run_id read from .swf/current_run.
    (work_repo / ".swf" / "current_run").write_text("../../../tmp/x\n", encoding="utf-8")
    res_ptr = run_ctl("status", "--repo", str(work_repo), "--json")
    assert res_ptr.returncode == 1
    assert "Invalid run_id" in res_ptr.stdout

    # Also validate run_id read from current_target.json.
    bad_target_id = "/".join(["..", "..", "..", "tmp", "x"])
    pointer = TEST_BUNDLE_ROOT / ".swf" / "current_target.json"
    pointer.write_text(json.dumps({"repo_root": str(work_repo), "run_id": bad_target_id}), encoding="utf-8")
    res_target = run_ctl("status", "--json", cwd=SWF_ROOT)
    assert res_target.returncode == 1
    assert "Invalid run_id" in res_target.stdout


def test_branch_validation_always_enforced_without_create_branch(work_repo: Path) -> None:
    invalid_branches = [
        "main",
        "master",
        "HEAD",
        "HEAD:main",
        "swf/foo..bar",
        "swf/has space",
        "-leading-dash",
        "swf/bad\x01ctrl",
        "",
    ]
    for bad_branch in invalid_branches:
        res = run_ctl("init", "--repo", str(work_repo), "--issue", "#804", f"--branch={bad_branch}", "--json")
        assert res.returncode == 1, f"expected exit 1 for branch {bad_branch!r}, got {res.returncode}: {res.stderr}"


def test_init_create_branch_preserves_existing_branch_commits(work_repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(work_repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(work_repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(work_repo), check=True)
    (work_repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(work_repo), check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(work_repo), check=True, capture_output=True)

    # Create feature branch with an existing commit, then return to main.
    subprocess.run(["git", "checkout", "-b", "swf/existing-work"], cwd=str(work_repo), check=True, capture_output=True)
    (work_repo / "work.txt").write_text("precious commit\n", encoding="utf-8")
    subprocess.run(["git", "add", "work.txt"], cwd=str(work_repo), check=True)
    subprocess.run(["git", "commit", "-m", "keep me"], cwd=str(work_repo), check=True, capture_output=True)
    expected_sha = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    subprocess.run(["git", "checkout", "main"], cwd=str(work_repo), check=True, capture_output=True)

    res = run_ctl(
        "init",
        "--repo",
        str(work_repo),
        "--issue",
        "#805",
        "--branch",
        "swf/existing-work",
        "--create-branch",
        "--json",
    )
    assert res.returncode == 0, res.stdout + res.stderr

    current_branch = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    current_sha = subprocess.run(
        ["git", "-C", str(work_repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert current_branch == "swf/existing-work"
    assert current_sha == expected_sha
    assert (work_repo / "work.txt").read_text(encoding="utf-8") == "precious commit\n"


def test_parse_space_separated_token_budget_and_non_utf8_playbook(work_repo: Path) -> None:
    pb = work_repo / "spaced_tokens.md"
    pb.write_text(
        make_md_playbook(
            [
                {"id": 1, "title": "Space Thousands", "token_budget": "- `100 000` tokens"},
                {"id": 2, "title": "Comma Thousands", "token_budget": "- `125,000` tokens"},
            ]
        ),
        encoding="utf-8",
    )
    res = run_ctl("validate-playbook", "--playbook", str(pb), "--standalone", "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    assert data["milestones"][0]["token_budget"] == 100000
    assert data["milestones"][1]["token_budget"] == 125000

    bad_utf8 = work_repo / "binary.md"
    bad_utf8.write_bytes(b"\xff\xfe\x00\x80invalid utf8")
    res_bad = run_ctl("validate-playbook", "--playbook", str(bad_utf8), "--standalone", "--json")
    assert res_bad.returncode == 1
    assert "Traceback" not in res_bad.stderr
    assert "UTF-8" in res_bad.stdout


def test_record_pr_sha_mismatch_blocks_merge_and_merge_clears_target_pointer(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#806", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    for m_id in ("1", "2"):
        assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", m_id, "--json").returncode == 0
        assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0
        assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0

    evidence = work_repo / "pr_review.md"
    evidence.write_text("Approved SHA aaa111\n", encoding="utf-8")

    mismatch = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--number",
        "42",
        "--head-sha",
        "bbb222",
        "--approved-sha",
        "aaa111",
        "--review-evidence-file",
        str(evidence),
        "--copilot-approved",
        "--unresolved-threads",
        "0",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert mismatch.returncode == 2
    mismatch_data = json.loads(mismatch.stdout)
    assert any("approval SHA mismatch" in g for g in mismatch_data["unmet_gates"])

    pointer = TEST_BUNDLE_ROOT / ".swf" / "current_target.json"
    assert pointer.is_file()

    ok_merge = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--number",
        "42",
        "--head-sha",
        "bbb222",
        "--approved-sha",
        "bbb222",
        "--review-evidence-file",
        str(evidence),
        "--copilot-approved",
        "--unresolved-threads",
        "0",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert ok_merge.returncode == 0, ok_merge.stdout + ok_merge.stderr
    merged_data = json.loads(ok_merge.stdout)
    assert merged_data["status"] == "merged"
    assert merged_data["pr"]["head_sha"] == "bbb222"
    assert merged_data["pr"]["approved_sha"] == "bbb222"
    assert merged_data["pr"]["review_evidence_file"] == str(evidence.resolve())
    assert not pointer.exists()


def test_repo_precedence_cwd_current_run_beats_current_target_pointer(work_repo: Path) -> None:
    init1 = run_ctl("init", "--repo", str(work_repo), "--issue", "#807", "--json")
    assert init1.returncode == 0
    run1 = json.loads(init1.stdout)["run_id"]

    other_repo = Path(tempfile.mkdtemp(prefix="other_prec_", dir=str(SCRATCH_ROOT)))
    try:
        # Initializing other_repo updates current_target.json to point to other_repo.
        init2 = run_ctl("init", "--repo", str(other_repo), "--issue", "#808", "--json")
        assert init2.returncode == 0
        run2 = json.loads(init2.stdout)["run_id"]

        # Running from work_repo (which has .swf/current_run) must pick work_repo over current_target.json.
        st_cwd = run_ctl("status", "--json", cwd=work_repo)
        assert st_cwd.returncode == 0, st_cwd.stderr
        assert json.loads(st_cwd.stdout)["run_id"] == run1

        # Running from SWF_ROOT (no .swf/current_run) falls back to current_target.json (other_repo).
        st_ptr = run_ctl("status", "--json", cwd=SWF_ROOT)
        assert st_ptr.returncode == 0, st_ptr.stderr
        assert json.loads(st_ptr.stdout)["run_id"] == run2
    finally:
        shutil.rmtree(other_repo, ignore_errors=True)


def test_rejects_nan_infinity_and_bool_in_json_playbook_and_state(work_repo: Path) -> None:
    for bad_const in ("NaN", "Infinity", "-Infinity"):
        pb = work_repo / f"bad_{bad_const}.json"
        pb.write_text(
            '{"milestones": [{"id": 1, "title": "One", "estimated_minutes": '
            + bad_const
            + ', "token_budget": 100000, "exact_build_plan": "Detailed build plan text here.", "tests_and_criteria": "Detailed test criteria text here."}]}',
            encoding="utf-8",
        )
        res = run_ctl("validate-playbook", "--playbook", str(pb), "--standalone", "--allow-large", "--json")
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert "Invalid JSON numeric constant" in res.stdout

    pb_bool = work_repo / "bool.json"
    pb_bool.write_text(
        json.dumps(
            {
                "milestones": [
                    {
                        "id": 1,
                        "title": "Bool Budget",
                        "estimated_minutes": True,
                        "token_budget": True,
                        "exact_build_plan": "Detailed build plan text here for testing.",
                        "tests_and_criteria": "Detailed test criteria text here for testing.",
                    },
                    {
                        "id": 2,
                        "title": "Valid Two",
                        "estimated_minutes": 10,
                        "token_budget": 100000,
                        "exact_build_plan": "Detailed build plan text here for testing.",
                        "tests_and_criteria": "Detailed test criteria text here for testing.",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    res_bool = run_ctl("validate-playbook", "--playbook", str(pb_bool), "--standalone", "--json")
    assert res_bool.returncode == 1
    assert "Traceback" not in res_bool.stderr

    # State file with NaN constant must fail cleanly with exit 1.
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#901", "--json").returncode == 0
    run_id = (work_repo / ".swf" / "current_run").read_text(encoding="utf-8").strip()
    state_file = work_repo / ".swf" / "runs" / run_id / "state.json"
    state_file.write_text('{"status": "planning", "estimated_total_minutes": NaN, "milestones": [], "pr": {}}', encoding="utf-8")
    res_state = run_ctl("status", "--repo", str(work_repo), "--json")
    assert res_state.returncode == 1
    assert "Traceback" not in res_state.stderr
    assert "Invalid JSON numeric constant" in res_state.stdout


def test_malformed_state_json_shapes_rejected_cleanly(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#902", "--json").returncode == 0
    run_id = (work_repo / ".swf" / "current_run").read_text(encoding="utf-8").strip()
    state_file = work_repo / ".swf" / "runs" / run_id / "state.json"

    for payload in (
        {"status": "in_progress", "milestones": ["x"], "pr": {}},
        {"status": "in_progress", "milestones": [], "pr": "not-an-object"},
        ["not-an-object"],
    ):
        state_file.write_text(json.dumps(payload), encoding="utf-8")
        res = run_ctl("status", "--repo", str(work_repo), "--json")
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert json.loads(res.stdout)["ok"] is False


def test_optional_file_arguments_must_exist_and_be_regular_files(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#903", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    missing = work_repo / "does_not_exist.md"
    subdir = work_repo / "a_dir"
    subdir.mkdir()

    # --summary-file missing or directory.
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--summary-file", str(missing), "--json").returncode == 1
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--summary-file", str(subdir), "--json").returncode == 1
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0

    # --report-file missing or directory on record-review.
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--report-file", str(missing), "--json").returncode == 1
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--report-file", str(subdir), "--json").returncode == 1
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 0

    # --report-file missing on record-test, then FAIL into replan.
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--report-file", str(missing), "--json").returncode == 1
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--json").returncode == 0

    # --plan-file missing or directory on record-replan.
    assert run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--plan-file", str(missing), "--json").returncode == 1
    assert run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--plan-file", str(subdir), "--json").returncode == 1

    # --review-evidence-file missing or directory on record-pr.
    assert run_ctl("record-pr", "--repo", str(work_repo), "--review-evidence-file", str(missing), "--json").returncode == 1
    assert run_ctl("record-pr", "--repo", str(work_repo), "--review-evidence-file", str(subdir), "--json").returncode == 1


def test_post_merged_terminal_immutability_and_missing_sha_merge_block(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#904", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    for m_id in ("1", "2"):
        assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", m_id, "--json").returncode == 0
        assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0
        assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", m_id, "--verdict", "PASS", "--json").returncode == 0

    # Only head_sha provided (missing approved_sha) -> blocked with exit 2.
    only_head = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--head-sha",
        "111aaa",
        "--copilot-approved",
        "--unresolved-threads",
        "0",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert only_head.returncode == 2
    assert any("approved_sha" in g for g in json.loads(only_head.stdout)["unmet_gates"])

    # Matching head_sha and approved_sha -> succeeds.
    ok = run_ctl(
        "record-pr",
        "--repo",
        str(work_repo),
        "--head-sha",
        "111aaa",
        "--approved-sha",
        "111aaa",
        "--copilot-approved",
        "--unresolved-threads",
        "0",
        "--ci-passed",
        "--merged",
        "--json",
    )
    assert ok.returncode == 0, ok.stdout

    # Once merged, all mutating commands refuse with exit 2.
    assert run_ctl("record-pr", "--repo", str(work_repo), "--ci-failed", "--json").returncode == 2
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 2
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 2
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "PASS", "--json").returncode == 2
    assert run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 2
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 2


def test_warm_executor_reuse_on_small_vs_large_fixes(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#905", "--max-fix-attempts", "5", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    # Fresh build: no executor reuse.
    na0 = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na0["action"] == "build"
    assert na0["fix_size"] is None
    assert na0["reuse_executor_agent_id"] is None

    # Record initial build with executor_agent_id.
    rb = run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--executor-agent-id", "exec-m1-warm", "--json")
    assert rb.returncode == 0, rb.stdout
    assert json.loads(rb.stdout)["executor_agent_id"] == "exec-m1-warm"

    # In review phase: no executor reuse.
    na_rev = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na_rev["action"] == "review"
    assert na_rev["reuse_executor_agent_id"] is None

    # Review REJECT with default --fix-size small -> next-action suggests warm reuse.
    rej_small = run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "REJECT", "--json")
    assert rej_small.returncode == 0
    assert json.loads(rej_small.stdout)["fix_size"] == "small"

    na_small = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na_small["action"] == "build"
    assert na_small["fix_size"] == "small"
    assert na_small["reuse_executor_agent_id"] == "exec-m1-warm"

    # Rebuild and REJECT with --fix-size large -> next-action must NOT reuse executor.
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    rej_large = run_ctl(
        "record-review",
        "--repo",
        str(work_repo),
        "--milestone",
        "1",
        "--verdict",
        "REJECT",
        "--fix-size",
        "large",
        "--json",
    )
    assert rej_large.returncode == 0
    assert json.loads(rej_large.stdout)["fix_size"] == "large"

    na_large = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na_large["action"] == "build"
    assert na_large["fix_size"] == "large"
    assert na_large["reuse_executor_agent_id"] is None

    # Fresh executor rebuilds with a new agent id, passes review, fails test -> replan.
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--executor-agent-id", "exec-m1-v2", "--json").returncode == 0
    assert run_ctl("record-review", "--repo", str(work_repo), "--milestone", "1", "--verdict", "APPROVE", "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--json").returncode == 0

    # record-replan with --fix-size small -> fix_build reuses exec-m1-v2.
    rep_small = run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--fix-size", "small", "--json")
    assert rep_small.returncode == 0
    assert json.loads(rep_small.stdout)["fix_size"] == "small"

    na_fix_small = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na_fix_small["action"] == "fix_build"
    assert na_fix_small["fix_size"] == "small"
    assert na_fix_small["reuse_executor_agent_id"] == "exec-m1-v2"

    # Fail test again and replan with --fix-size large -> fix_build does NOT reuse executor.
    assert run_ctl("record-build", "--repo", str(work_repo), "--milestone", "1", "--json").returncode == 0
    assert run_ctl("record-test", "--repo", str(work_repo), "--milestone", "1", "--verdict", "FAIL", "--json").returncode == 0
    rep_large = run_ctl("record-replan", "--repo", str(work_repo), "--milestone", "1", "--fix-size", "large", "--json")
    assert rep_large.returncode == 0
    assert json.loads(rep_large.stdout)["fix_size"] == "large"

    na_fix_large = json.loads(run_ctl("next-action", "--repo", str(work_repo), "--json").stdout)
    assert na_fix_large["action"] == "fix_build"
    assert na_fix_large["fix_size"] == "large"
    assert na_fix_large["reuse_executor_agent_id"] is None


def test_corrupt_milestone_fix_attempts_string_rejected_cleanly(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#906", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    run_id = (work_repo / ".swf" / "current_run").read_text(encoding="utf-8").strip()
    state_file = work_repo / ".swf" / "runs" / run_id / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    state["milestones"][0]["fix_attempts"] = "x"
    state_file.write_text(json.dumps(state), encoding="utf-8")

    for cmd in (
        ("next-action", "--repo", str(work_repo), "--json"),
        ("record-build", "--repo", str(work_repo), "--milestone", "1", "--json"),
        ("status", "--repo", str(work_repo), "--json"),
    ):
        res = run_ctl(*cmd)
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert "fix_attempts" in json.loads(res.stdout)["error"]


def test_corrupt_milestone_missing_id_rejected_cleanly(work_repo: Path) -> None:
    assert run_ctl("init", "--repo", str(work_repo), "--issue", "#907", "--json").returncode == 0
    pb = work_repo / "pb.md"
    pb.write_text(two_milestone_md(), encoding="utf-8")
    assert run_ctl("validate-playbook", "--repo", str(work_repo), "--playbook", str(pb), "--json").returncode == 0

    run_id = (work_repo / ".swf" / "current_run").read_text(encoding="utf-8").strip()
    state_file = work_repo / ".swf" / "runs" / run_id / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))
    del state["milestones"][0]["id"]
    state_file.write_text(json.dumps(state), encoding="utf-8")

    for cmd in (
        ("next-action", "--repo", str(work_repo), "--json"),
        ("record-build", "--repo", str(work_repo), "--milestone", "1", "--json"),
        ("status", "--repo", str(work_repo), "--json"),
    ):
        res = run_ctl(*cmd)
        assert res.returncode == 1
        assert "Traceback" not in res.stderr
        assert "milestones[0].id" in json.loads(res.stdout)["error"]
