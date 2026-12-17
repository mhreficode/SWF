#!/usr/bin/env python3
"""SWF Stage 4 PR, Remote Copilot Review, Thread Resolution, and Merge Engine.

Python 3 standard library only. Defaults to safe `--dry-run` mode backed by a
real local bare git remote and deterministic Remote Copilot review simulator
unless `--live` with `--allow-live-repo <owner/repo>` is explicitly passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import swf_ctl  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_GATE_REFUSED = 2
EXIT_ACTIONABLE_REVIEW_COMMENTS = 10

PROTECTED_BRANCHES = {"main", "master", "HEAD"}
COPILOT_REVIEWER_LOGINS = (
    "copilot-pull-request-reviewer[bot]",
    "copilot-pull-request-reviewer",
)
COPILOT_BOT_EXACT_LOGINS = {
    "copilot-pull-request-reviewer",
    "copilot-pull-request-reviewer[bot]",
    "github-copilot",
    "github-copilot[bot]",
}
PAGINATION_OVERFLOW_REASON = "pagination_overflow_requires_manual_or_paginated_check"
BLOCKING_BODY_PATTERNS = (
    re.compile(r"\bblocking\s*:", re.IGNORECASE),
    re.compile(r"\[blocking\]", re.IGNORECASE),
    re.compile(r"\bblocker\s*:", re.IGNORECASE),
    re.compile(r"\bcritical\s*:", re.IGNORECASE),
    re.compile(r"\bmust\s+fix\b", re.IGNORECASE),
    re.compile(r"\bchanges\s+requested\b", re.IGNORECASE),
    re.compile(r"\bsecurity\s+vulnerability\b", re.IGNORECASE),
)

PR_REVIEW_GRAPHQL = """
query($owner: String!, $repo: String!, $pr: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr) {
      headRefOid
      reviews(last: 20) {
        pageInfo { hasNextPage }
        nodes {
          author { __typename login }
          state
          body
          submittedAt
          commit { oid }
        }
      }
      reviewThreads(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          comments(first: 20) {
            pageInfo { hasNextPage }
            nodes {
              author { __typename login }
              body
              createdAt
            }
          }
        }
      }
      commits(last: 1) {
        nodes {
          commit {
            oid
            statusCheckRollup { state }
          }
        }
      }
    }
  }
}
""".strip()

RESOLVE_THREAD_GRAPHQL = """
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread {
      id
      isResolved
    }
  }
}
""".strip()

CommandRunner = Callable[
    [list[str], Path | None, dict[str, str] | None],
    subprocess.CompletedProcess[str],
]


class SwfPrError(Exception):
    """Structured Stage 4 PR engine error with explicit exit code."""

    def __init__(
        self,
        message: str,
        exit_code: int = EXIT_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.details = details or {}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_runner(
    cmd: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def is_copilot_author(author: dict[str, Any] | None) -> bool:
    """Return True only for verified GitHub Bot accounts with exact Copilot login."""
    if not isinstance(author, dict):
        return False
    if author.get("__typename") != "Bot":
        return False
    login = author.get("login")
    if not isinstance(login, str) or not login.strip():
        return False
    return login.strip().lower() in COPILOT_BOT_EXACT_LOGINS


def _parse_json_object(raw: str, context: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SwfPrError(f"Failed to parse JSON from {context}: {exc}", exit_code=EXIT_ERROR) from exc
    if not isinstance(data, dict):
        raise SwfPrError(f"Expected JSON object from {context}.", exit_code=EXIT_ERROR)
    return data


def has_blocking_markers(body: str | None) -> bool:
    if not isinstance(body, str) or not body.strip():
        return False
    return any(pattern.search(body) for pattern in BLOCKING_BODY_PATTERNS)


def _reject_tmp_path(path: Path, label: str) -> None:
    resolved = path.resolve()
    if resolved == Path("/tmp") or resolved.is_relative_to(Path("/tmp")):
        raise SwfPrError(
            f"{label} must not be located inside /tmp: {resolved}",
            exit_code=EXIT_ERROR,
        )


def _looks_like_network_remote(url: str) -> bool:
    lowered = url.strip().lower()
    return (
        lowered.startswith(("http://", "https://", "ssh://", "git://", "ftps://", "ftp://"))
        or bool(re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:", url.strip()))
    )


def _next_round_file(pr_dir: Path) -> tuple[int, Path]:
    pr_dir.mkdir(parents=True, exist_ok=True)
    max_round = 0
    for path in pr_dir.glob("round-*.json"):
        match = re.fullmatch(r"round-(\d+)\.json", path.name)
        if match:
            max_round = max(max_round, int(match.group(1)))
    next_num = max_round + 1
    return next_num, pr_dir / f"round-{next_num}.json"


class SwfPrEngine:
    """Stage 4 PR + Remote Copilot Review + Fix/Merge controller."""

    def __init__(
        self,
        *,
        repo_root: Path,
        run_id: str | None = None,
        live: bool = False,
        mock_dir: Path | None = None,
        mock_scenario: str = "two_round",
        allow_live_repo: str | None = None,
        base: str = "main",
        remote: str | None = None,
        runner: CommandRunner | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.run_id_arg = run_id
        self.live = live
        self.mock_scenario = mock_scenario
        self.allow_live_repo = (
            allow_live_repo
            if allow_live_repo is not None
            else os.environ.get("SWF_ALLOW_LIVE_REPO", "").strip() or None
        )
        self.base = base
        self.remote = remote
        self.runner: CommandRunner = runner or default_runner
        self.sleep_fn: Callable[[float], None] = sleep_fn or time.sleep
        self._explicit_mock_dir = mock_dir.resolve() if mock_dir is not None else None
        if self._explicit_mock_dir is not None:
            _reject_tmp_path(self._explicit_mock_dir, "--mock-dir")
        self._verified_live_repo: str | None = None

    def _run_cmd(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        proc = self.runner(cmd, cwd if cwd is not None else self.repo_root, env)
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise SwfPrError(
                f"Command failed ({proc.returncode}): {' '.join(cmd)}" + (f": {detail}" if detail else ""),
                exit_code=EXIT_ERROR,
                details={"command": cmd, "returncode": proc.returncode, "stderr": proc.stderr, "stdout": proc.stdout},
            )
        return proc

    def _load_state(self) -> tuple[str, dict[str, Any], Path]:
        try:
            run_id, state = swf_ctl.load_state(self.repo_root, self.run_id_arg)
        except swf_ctl.SwfError as exc:
            raise SwfPrError(exc.message, exit_code=exc.exit_code, details=exc.details) from exc
        run_dir = swf_ctl.run_dir_for(self.repo_root, run_id)
        return run_id, state, run_dir

    def _mock_dir_for(self, run_dir: Path) -> Path:
        target = self._explicit_mock_dir if self._explicit_mock_dir is not None else (run_dir / "pr" / "mock")
        _reject_tmp_path(target, "mock_dir")
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _mock_state_path(self, run_dir: Path) -> Path:
        return self._mock_dir_for(run_dir) / "mock_pr_state.json"

    def _load_mock_state(self, run_dir: Path) -> dict[str, Any]:
        path = self._mock_state_path(run_dir)
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SwfPrError(f"Failed to read mock PR state {path}: {exc}", exit_code=EXIT_ERROR) from exc
        if not isinstance(data, dict):
            raise SwfPrError(f"Invalid mock PR state in {path}: expected JSON object.", exit_code=EXIT_ERROR)
        return data

    def _save_mock_state(self, run_dir: Path, data: dict[str, Any]) -> Path:
        path = self._mock_state_path(run_dir)
        swf_ctl.atomic_write_json(path, data)
        return path

    def _record_pr(
        self,
        run_id: str,
        *,
        number: int | None = None,
        url: str | None = None,
        head_sha: str | None = None,
        approved_sha: str | None = None,
        review_evidence_file: str | None = None,
        review_requested: bool = False,
        copilot_approved: bool = False,
        copilot_changes_requested: bool = False,
        unresolved_threads: int | None = None,
        ci_passed: bool = False,
        ci_failed: bool = False,
        merged: bool = False,
    ) -> tuple[dict[str, Any], int]:
        ns = argparse.Namespace(
            repo=str(self.repo_root),
            run_id=run_id,
            as_json=True,
            number=number,
            url=url,
            head_sha=head_sha,
            approved_sha=approved_sha,
            review_evidence_file=review_evidence_file,
            review_requested=review_requested,
            copilot_approved=copilot_approved,
            copilot_changes_requested=copilot_changes_requested,
            unresolved_threads=unresolved_threads,
            ci_passed=ci_passed,
            ci_failed=ci_failed,
            merged=merged,
        )
        try:
            return swf_ctl.cmd_record_pr(ns)
        except swf_ctl.SwfError as exc:
            raise SwfPrError(exc.message, exit_code=exc.exit_code, details=exc.details) from exc

    def _current_branch(self) -> str:
        proc = self._run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], check=True)
        branch = proc.stdout.strip()
        if not branch:
            raise SwfPrError("Unable to determine current git branch.", exit_code=EXIT_ERROR)
        return branch

    def _head_sha(self) -> str:
        proc = self._run_cmd(["git", "rev-parse", "HEAD"], check=True)
        sha = proc.stdout.strip()
        if not sha:
            raise SwfPrError("Unable to determine current git HEAD SHA.", exit_code=EXIT_ERROR)
        return sha

    def _ensure_safe_feature_branch(self) -> str:
        branch = self._current_branch()
        if branch in PROTECTED_BRANCHES:
            raise SwfPrError(
                f"Refusing to push/PR from protected or detached branch '{branch}'. Switch to a feature branch.",
                exit_code=EXIT_ERROR,
            )
        return branch

    def _ensure_live_repo_guard(self) -> str:
        if self._verified_live_repo is not None:
            return self._verified_live_repo
        if not self.allow_live_repo:
            raise SwfPrError(
                "Safety guard: --live requires --allow-live-repo <owner/repo> or $SWF_ALLOW_LIVE_REPO.",
                exit_code=EXIT_ERROR,
            )
        proc = self._run_cmd(["gh", "repo", "view", "--json", "nameWithOwner"], check=True)
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise SwfPrError(f"Failed to parse `gh repo view` JSON: {exc}", exit_code=EXIT_ERROR) from exc
        actual = str(payload.get("nameWithOwner") or "").strip()
        if not actual:
            raise SwfPrError("`gh repo view --json nameWithOwner` returned empty nameWithOwner.", exit_code=EXIT_ERROR)
        if actual.lower() != self.allow_live_repo.strip().lower():
            raise SwfPrError(
                f"Safety guard: repository '{actual}' does not match --allow-live-repo '{self.allow_live_repo}'.",
                exit_code=EXIT_ERROR,
            )
        self._verified_live_repo = actual
        return actual

    def _split_owner_repo(self, name_with_owner: str) -> tuple[str, str]:
        parts = name_with_owner.split("/", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise SwfPrError(f"Invalid repository identifier '{name_with_owner}'. Expected 'owner/repo'.", exit_code=EXIT_ERROR)
        return parts[0], parts[1]

    def _is_within_allowed_workspace(self, candidate: Path) -> bool:
        resolved = candidate.resolve()
        if resolved == Path("/tmp") or resolved.is_relative_to(Path("/tmp")):
            return False

        env_allowed = os.environ.get("SWF_ALLOWED_ROOT", "").strip()
        if env_allowed:
            allowed_root = Path(env_allowed).expanduser().resolve()
            return resolved == allowed_root or resolved.is_relative_to(allowed_root)

        bundle_root = swf_ctl.get_swf_bundle_root().resolve()
        if resolved == bundle_root or resolved.is_relative_to(bundle_root):
            return True

        workspace_ceiling = swf_ctl.SWF_ROOT.parent.parent.resolve()
        for root in (self.repo_root.resolve(), self.repo_root.parent.resolve()):
            if (root == workspace_ceiling or root.is_relative_to(workspace_ceiling)) and (
                resolved == root or resolved.is_relative_to(root)
            ):
                return True
        return False

    def _resolve_dry_run_remote(self, run_dir: Path) -> tuple[str, Path]:
        """Resolve local bare git remote for dry-run pushes and merges."""
        if self.remote is None:
            origin_check = self._run_cmd(["git", "remote", "get-url", "--push", "origin"])
            if origin_check.returncode == 0:
                origin_url = origin_check.stdout.strip()
                if (
                    origin_url
                    and origin_url != "DISABLED_NO_PUSH"
                    and not _looks_like_network_remote(origin_url)
                ):
                    candidate = Path(origin_url)
                    if not candidate.is_absolute():
                        candidate = (self.repo_root / candidate).resolve()
                    else:
                        candidate = candidate.resolve()
                    if not self._is_within_allowed_workspace(candidate):
                        raise SwfPrError(
                            f"Refusing to push to local origin outside allowed workspace: {candidate}",
                            exit_code=EXIT_ERROR,
                        )
                    if candidate.exists():
                        return "origin", candidate

        mock_dir = self._mock_dir_for(run_dir)
        bare_path = mock_dir / "remote.git"
        if not bare_path.exists():
            self._run_cmd(["git", "init", "--bare", str(bare_path)], check=True)
            # Ensure base branch exists in bare remote so merge into base works cleanly.
            base_check = self._run_cmd(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{self.base}"])
            if base_check.returncode == 0:
                self._run_cmd(
                    ["git", "push", str(bare_path), f"refs/heads/{self.base}:refs/heads/{self.base}"],
                    check=True,
                )
            else:
                self._run_cmd(["git", "push", str(bare_path), f"HEAD:refs/heads/{self.base}"], check=True)
            self._run_cmd(["git", "--git-dir", str(bare_path), "symbolic-ref", "HEAD", f"refs/heads/{self.base}"])

        remote_name = self.remote or "swf-mock"
        existing = self._run_cmd(["git", "remote", "get-url", remote_name])
        if existing.returncode == 0:
            self._run_cmd(["git", "remote", "set-url", remote_name, str(bare_path)], check=True)
        else:
            self._run_cmd(["git", "remote", "add", remote_name, str(bare_path)], check=True)
        return remote_name, bare_path

    def _detect_changed_file(self) -> str:
        proc = self._run_cmd(["git", "diff", "--name-only", f"{self.base}..HEAD"])
        if proc.returncode == 0:
            files = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            if files:
                return files[0]
        tracked = self._run_cmd(["git", "ls-files"])
        if tracked.returncode == 0:
            files = [line.strip() for line in tracked.stdout.splitlines() if line.strip()]
            if files:
                return files[0]
        return "README.md"

    def push(self) -> tuple[dict[str, Any], int]:
        run_id, _state, run_dir = self._load_state()
        branch = self._ensure_safe_feature_branch()
        head_sha = self._head_sha()

        if self.live:
            self._ensure_live_repo_guard()
            remote_name = self.remote or "origin"
            url_proc = self._run_cmd(["git", "remote", "get-url", "--push", remote_name], check=True)
            push_url = url_proc.stdout.strip()
            if not push_url or push_url == "DISABLED_NO_PUSH":
                raise SwfPrError(
                    f"Push blocked: remote '{remote_name}' push URL is '{push_url or 'empty'}'.",
                    exit_code=EXIT_ERROR,
                )
            self._run_cmd(["git", "push", "-u", remote_name, branch], check=True)
            self._record_pr(run_id, head_sha=head_sha)
            return (
                {
                    "ok": True,
                    "mode": "live",
                    "action": "push",
                    "run_id": run_id,
                    "remote": remote_name,
                    "branch": branch,
                    "head_sha": head_sha,
                },
                EXIT_OK,
            )

        remote_name, bare_path = self._resolve_dry_run_remote(run_dir)
        self._run_cmd(["git", "push", "-u", remote_name, branch], check=True)
        mock_state = self._load_mock_state(run_dir)
        mock_state["remote"] = remote_name
        mock_state["bare_remote_path"] = str(bare_path)
        mock_state["branch"] = branch
        mock_state["base"] = self.base
        mock_state["pushed_sha"] = head_sha
        mock_state["updated_at"] = utc_now()
        self._save_mock_state(run_dir, mock_state)
        self._record_pr(run_id, head_sha=head_sha)
        return (
            {
                "ok": True,
                "mode": "dry-run",
                "action": "push",
                "run_id": run_id,
                "remote": remote_name,
                "bare_remote_path": str(bare_path),
                "branch": branch,
                "head_sha": head_sha,
            },
            EXIT_OK,
        )

    def _build_default_pr_body(self, state: dict[str, Any], run_dir: Path) -> Path:
        pr_dir = run_dir / "pr"
        pr_dir.mkdir(parents=True, exist_ok=True)
        body_path = pr_dir / "pr-body.md"
        lines = [
            f"## Summary",
            f"- Issue / Request: {state.get('issue_ref')}",
            f"- SWF Run: `{state.get('run_id')}`",
            f"- Branch: `{state.get('branch')}`",
            "",
            "## Milestones",
        ]
        for m in state.get("milestones", []):
            lines.append(f"- Milestone {m.get('id')}: {m.get('title')} (`{m.get('phase')}`)")
        lines.append("")
        swf_ctl.atomic_write_text(body_path, "\n".join(lines))
        return body_path

    def open_pr(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        body_file: str | None = None,
    ) -> tuple[dict[str, Any], int]:
        run_id, state, run_dir = self._load_state()
        branch = self._ensure_safe_feature_branch()
        head_sha = self._head_sha()
        pr_title = (title or f"SWF: {state.get('issue_ref') or branch}").strip()

        if body_file is not None:
            resolved_body_file = Path(body_file).expanduser().resolve()
            if not resolved_body_file.is_file():
                raise SwfPrError(f"--body-file not found: {resolved_body_file}", exit_code=EXIT_ERROR)
        elif body is not None:
            pr_dir = run_dir / "pr"
            pr_dir.mkdir(parents=True, exist_ok=True)
            resolved_body_file = pr_dir / "pr-body.md"
            swf_ctl.atomic_write_text(resolved_body_file, body if body.endswith("\n") else body + "\n")
        else:
            resolved_body_file = self._build_default_pr_body(state, run_dir)

        if self.live:
            self._ensure_live_repo_guard()
            view_proc = self._run_cmd(["gh", "pr", "view", "--json", "number,url,headRefOid"])
            created = False
            if view_proc.returncode == 0 and view_proc.stdout.strip():
                pr_data = _parse_json_object(view_proc.stdout, "gh pr view")
            else:
                self._run_cmd(
                    [
                        "gh",
                        "pr",
                        "create",
                        "--base",
                        self.base,
                        "--head",
                        branch,
                        "--title",
                        pr_title,
                        "--body-file",
                        str(resolved_body_file),
                    ],
                    check=True,
                )
                created = True
                refetch = self._run_cmd(["gh", "pr", "view", "--json", "number,url,headRefOid"], check=True)
                pr_data = _parse_json_object(refetch.stdout, "gh pr view")

            if "number" not in pr_data or "url" not in pr_data:
                raise SwfPrError("`gh pr view` output missing required 'number' or 'url' fields.", exit_code=EXIT_ERROR)
            pr_number = int(pr_data["number"])
            pr_url = str(pr_data["url"])
            pr_head_sha = str(pr_data.get("headRefOid") or head_sha)
            self._record_pr(run_id, number=pr_number, url=pr_url, head_sha=pr_head_sha)
            return (
                {
                    "ok": True,
                    "mode": "live",
                    "action": "open-pr",
                    "created": created,
                    "run_id": run_id,
                    "number": pr_number,
                    "url": pr_url,
                    "branch": branch,
                    "base": self.base,
                    "head_sha": pr_head_sha,
                },
                EXIT_OK,
            )

        mock_state = self._load_mock_state(run_dir)
        created = False
        if mock_state.get("number") and mock_state.get("branch") == branch and not mock_state.get("merged"):
            pr_number = int(mock_state["number"])
            pr_url = str(mock_state["url"])
        else:
            pr_number = int(mock_state.get("number") or 1)
            pr_url = f"https://mock.github.local/{self.repo_root.name}/pull/{pr_number}"
            created = True
            mock_state.setdefault("round", 0)
            mock_state.setdefault("threads", [])
            mock_state.setdefault("reviews", [])
            mock_state.setdefault("merged", False)

        mock_state.update(
            {
                "number": pr_number,
                "url": pr_url,
                "title": pr_title,
                "body_file": str(resolved_body_file),
                "branch": branch,
                "base": self.base,
                "head_sha": head_sha,
                "scenario": mock_state.get("scenario") or self.mock_scenario,
                "updated_at": utc_now(),
            }
        )
        self._save_mock_state(run_dir, mock_state)
        self._record_pr(run_id, number=pr_number, url=pr_url, head_sha=head_sha)
        return (
            {
                "ok": True,
                "mode": "dry-run",
                "action": "open-pr",
                "created": created,
                "run_id": run_id,
                "number": pr_number,
                "url": pr_url,
                "branch": branch,
                "base": self.base,
                "head_sha": head_sha,
                "scenario": mock_state["scenario"],
            },
            EXIT_OK,
        )

    def _resolve_pr_number(self, state: dict[str, Any]) -> int:
        pr = state.get("pr", {})
        if isinstance(pr.get("number"), int):
            return pr["number"]
        if self.live:
            view_proc = self._run_cmd(["gh", "pr", "view", "--json", "number"], check=True)
            data = _parse_json_object(view_proc.stdout, "gh pr view")
            if isinstance(data.get("number"), int):
                return data["number"]
        raise SwfPrError("No PR number found in state.json. Run `open-pr` first.", exit_code=EXIT_ERROR)

    def request_review(self) -> tuple[dict[str, Any], int]:
        run_id, state, run_dir = self._load_state()
        head_sha = self._head_sha()
        pr_number = self._resolve_pr_number(state)

        if self.live:
            name_with_owner = self._ensure_live_repo_guard()
            owner, repo = self._split_owner_repo(name_with_owner)
            endpoint = f"repos/{owner}/{repo}/pulls/{pr_number}/requested_reviewers"
            used_login: str | None = None
            last_error = ""
            for login in COPILOT_REVIEWER_LOGINS:
                proc = self._run_cmd(
                    [
                        "gh",
                        "api",
                        "--method",
                        "POST",
                        endpoint,
                        "-f",
                        f"reviewers[]={login}",
                    ]
                )
                if proc.returncode == 0:
                    used_login = login
                    break
                last_error = (proc.stderr or proc.stdout or "").strip()

            if used_login is None:
                edit_proc = self._run_cmd(
                    [
                        "gh",
                        "pr",
                        "edit",
                        str(pr_number),
                        "--add-reviewer",
                        "@copilot",
                    ]
                )
                if edit_proc.returncode == 0:
                    used_login = "@copilot"
                else:
                    last_error = (edit_proc.stderr or edit_proc.stdout or last_error).strip()

            if used_login is None:
                raise SwfPrError(
                    f"Failed to request Remote Copilot review on PR #{pr_number}: {last_error}",
                    exit_code=EXIT_ERROR,
                )

            self._record_pr(run_id, head_sha=head_sha, review_requested=True)
            return (
                {
                    "ok": True,
                    "mode": "live",
                    "action": "request-review",
                    "run_id": run_id,
                    "pr_number": pr_number,
                    "reviewer": used_login,
                    "head_sha": head_sha,
                },
                EXIT_OK,
            )

        mock_state = self._load_mock_state(run_dir)
        mock_state["review_requested"] = True
        mock_state["review_requested_at"] = utc_now()
        mock_state["head_sha"] = head_sha
        self._save_mock_state(run_dir, mock_state)
        self._record_pr(run_id, head_sha=head_sha, review_requested=True)
        return (
            {
                "ok": True,
                "mode": "dry-run",
                "action": "request-review",
                "run_id": run_id,
                "pr_number": pr_number,
                "reviewer": COPILOT_REVIEWER_LOGINS[0],
                "head_sha": head_sha,
            },
            EXIT_OK,
        )

    def _wait_review_dry_run(
        self,
        run_id: str,
        state: dict[str, Any],
        run_dir: Path,
    ) -> tuple[dict[str, Any], int]:
        head_sha = self._head_sha()
        pr_dir = run_dir / "pr"
        round_num, round_file = _next_round_file(pr_dir)
        mock_state = self._load_mock_state(run_dir)
        scenario = str(mock_state.get("scenario") or self.mock_scenario)
        prior_round = int(mock_state.get("round", 0))
        next_mock_round = prior_round + 1

        copilot_approved = False
        ci_passed = True
        review_state = "COMMENTED"
        review_body = ""
        threads: list[dict[str, Any]] = list(mock_state.get("threads", []))

        if scenario == "clean":
            copilot_approved = True
            ci_passed = True
            review_state = "APPROVED"
            review_body = "Simulated Remote Copilot review: all checks and changes look clean."
            threads = []
        elif scenario == "two_round":
            if next_mock_round == 1:
                changed_file = self._detect_changed_file()
                thread = {
                    "id": "PRRT_mock_1",
                    "isResolved": False,
                    "isOutdated": False,
                    "path": changed_file,
                    "line": 1,
                    "author": COPILOT_REVIEWER_LOGINS[0],
                    "body": (
                        "Actionable review comment: add an explicit edge-case guard and "
                        "verify regression test coverage for this change."
                    ),
                    "commit_sha": head_sha,
                    "created_at": utc_now(),
                }
                threads = [thread]
                mock_state["round_1_sha"] = head_sha
                copilot_approved = False
                ci_passed = True
                review_state = "COMMENTED"
                review_body = "Found 1 actionable inline comment to address before merge."
            else:
                unresolved = [t for t in threads if not t.get("isResolved")]
                round_1_sha = mock_state.get("round_1_sha")
                all_wont_fix = bool(threads) and all(
                    t.get("isResolved") and t.get("resolution_reason") == "wont-fix"
                    for t in threads
                )
                sha_advanced = bool(round_1_sha and head_sha != round_1_sha)
                if len(unresolved) == 0 and (sha_advanced or all_wont_fix):
                    copilot_approved = True
                    ci_passed = True
                    review_state = "APPROVED"
                    review_body = "Simulated Remote Copilot review Round 2: fixes verified, approved."
                else:
                    copilot_approved = False
                    ci_passed = True
                    review_state = "CHANGES_REQUESTED"
                    if unresolved:
                        review_body = f"{len(unresolved)} unresolved review thread(s) remain."
                    else:
                        review_body = "HEAD commit SHA has not advanced since Round 1 review."
        elif scenario == "custom":
            custom_file = self._mock_dir_for(run_dir) / "mock_scenario.json"
            custom_rounds: list[dict[str, Any]] = []
            if custom_file.is_file():
                try:
                    custom_cfg = _parse_json_object(
                        custom_file.read_text(encoding="utf-8"),
                        f"custom scenario file {custom_file}",
                    )
                except (OSError, UnicodeDecodeError) as exc:
                    raise SwfPrError(
                        f"Failed to read custom scenario file {custom_file}: {exc}",
                        exit_code=EXIT_ERROR,
                    ) from exc
                raw_rounds = custom_cfg.get("rounds", [])
                if not isinstance(raw_rounds, list):
                    raise SwfPrError(
                        f"Invalid custom scenario file {custom_file}: 'rounds' must be a list.",
                        exit_code=EXIT_ERROR,
                    )
                custom_rounds = list(raw_rounds)
            elif isinstance(mock_state.get("custom_rounds"), list):
                custom_rounds = list(mock_state["custom_rounds"])
            if not custom_rounds:
                raise SwfPrError(
                    f"Custom scenario requires rounds in {custom_file} or mock_pr_state.json['custom_rounds'].",
                    exit_code=EXIT_ERROR,
                )
            idx = min(next_mock_round - 1, len(custom_rounds) - 1)
            spec = custom_rounds[idx]
            review_state = str(spec.get("state", "COMMENTED")).upper()
            review_body = str(spec.get("body", ""))
            ci_passed = bool(spec.get("ci_passed", True))
            if "threads" in spec:
                threads = [
                    {
                        **t,
                        "commit_sha": t.get("commit_sha") or head_sha,
                        "author": t.get("author") or COPILOT_REVIEWER_LOGINS[0],
                    }
                    for t in spec["threads"]
                ]
            unresolved = [t for t in threads if not t.get("isResolved")]
            if review_state == "APPROVED" and len(unresolved) == 0:
                copilot_approved = True
            elif review_state == "COMMENTED" and len(unresolved) == 0 and not has_blocking_markers(review_body):
                copilot_approved = True
            else:
                copilot_approved = False
        else:
            raise SwfPrError(
                f"Unknown --mock-scenario '{scenario}'. Expected clean, two_round, or custom.",
                exit_code=EXIT_ERROR,
            )

        unresolved_threads = [t for t in threads if not t.get("isResolved")]
        round_payload: dict[str, Any] = {
            "round": round_num,
            "mode": "dry-run",
            "scenario": scenario,
            "timestamp": utc_now(),
            "pr_number": state.get("pr", {}).get("number") or mock_state.get("number"),
            "head_sha": head_sha,
            "reviewer": COPILOT_REVIEWER_LOGINS[0],
            "review_state": review_state,
            "review_body": review_body,
            "copilot_approved": copilot_approved,
            "approved_sha": head_sha if copilot_approved else None,
            "ci_passed": ci_passed,
            "unresolved_threads": len(unresolved_threads),
            "actionable_threads": unresolved_threads,
        }
        swf_ctl.atomic_write_json(round_file, round_payload)

        mock_state["round"] = next_mock_round
        mock_state["head_sha"] = head_sha
        mock_state["last_review_sha"] = head_sha
        mock_state["threads"] = threads
        mock_state["copilot_approved"] = copilot_approved
        mock_state["approved_sha"] = head_sha if copilot_approved else None
        mock_state["ci_passed"] = ci_passed
        mock_state.setdefault("reviews", []).append(
            {
                "round": round_num,
                "state": review_state,
                "body": review_body,
                "commit_sha": head_sha,
                "timestamp": round_payload["timestamp"],
            }
        )
        mock_state["updated_at"] = utc_now()
        self._save_mock_state(run_dir, mock_state)

        self._record_pr(
            run_id,
            head_sha=head_sha,
            approved_sha=head_sha if copilot_approved else None,
            review_evidence_file=str(round_file),
            copilot_approved=copilot_approved,
            copilot_changes_requested=not copilot_approved,
            unresolved_threads=len(unresolved_threads),
            ci_passed=ci_passed,
            ci_failed=not ci_passed,
        )

        exit_code = EXIT_OK if copilot_approved else EXIT_ACTIONABLE_REVIEW_COMMENTS
        result = {
            "ok": copilot_approved,
            "exit_code": exit_code,
            "action": "wait-review",
            "run_id": run_id,
            "round_file": str(round_file),
            **round_payload,
        }
        return result, exit_code

    def _query_live_pr_review(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        proc = self._run_cmd(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={PR_REVIEW_GRAPHQL}",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={repo}",
                "-F",
                f"pr={pr_number}",
            ],
            check=True,
        )
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise SwfPrError(f"Failed to parse GraphQL PR review response: {exc}", exit_code=EXIT_ERROR) from exc
        pr_node = (
            payload.get("data", {})
            .get("repository", {})
            .get("pullRequest")
        )
        if not isinstance(pr_node, dict):
            raise SwfPrError(
                f"GraphQL response missing repository.pullRequest for PR #{pr_number}.",
                exit_code=EXIT_ERROR,
                details={"response": payload},
            )
        return pr_node

    def _evaluate_live_pr_node(self, pr_node: dict[str, Any], fallback_sha: str) -> dict[str, Any]:
        commits_nodes = (pr_node.get("commits") or {}).get("nodes") or []
        latest_commit = (commits_nodes[-1].get("commit") or {}) if commits_nodes else {}
        head_sha = str(pr_node.get("headRefOid") or latest_commit.get("oid") or fallback_sha).strip()

        rollup = latest_commit.get("statusCheckRollup")
        if rollup is None:
            ci_state = "NONE"
            ci_passed = True
            ci_pending = False
        else:
            ci_state = str(rollup.get("state") or "UNKNOWN").upper()
            ci_passed = ci_state == "SUCCESS"
            ci_pending = ci_state in {"PENDING", "EXPECTED"}

        reviews_conn = pr_node.get("reviews") or {}
        reviews_has_next = bool((reviews_conn.get("pageInfo") or {}).get("hasNextPage"))
        reviews_nodes = reviews_conn.get("nodes") or []

        copilot_reviews = []
        for rev in reviews_nodes:
            if not isinstance(rev, dict):
                continue
            author = rev.get("author")
            commit_oid = (rev.get("commit") or {}).get("oid")
            if is_copilot_author(author) and (commit_oid == head_sha):
                copilot_reviews.append(rev)

        copilot_reviews.sort(key=lambda r: str(r.get("submittedAt") or ""))
        latest_review = copilot_reviews[-1] if copilot_reviews else None

        threads_conn = pr_node.get("reviewThreads") or {}
        threads_has_next = bool((threads_conn.get("pageInfo") or {}).get("hasNextPage"))
        thread_nodes = threads_conn.get("nodes") or []

        comments_has_next = False
        unresolved_threads: list[dict[str, Any]] = []
        for thread in thread_nodes:
            if not isinstance(thread, dict):
                continue
            comments_conn = thread.get("comments") or {}
            if bool((comments_conn.get("pageInfo") or {}).get("hasNextPage")):
                comments_has_next = True
            if thread.get("isResolved"):
                continue
            comments = comments_conn.get("nodes") or []
            valid_comments = [c for c in comments if isinstance(c, dict)]
            copilot_comments = [c for c in valid_comments if is_copilot_author(c.get("author"))]
            primary = copilot_comments[0] if copilot_comments else (valid_comments[0] if valid_comments else {})
            primary_author = primary.get("author") if isinstance(primary, dict) else {}
            unresolved_threads.append(
                {
                    "id": thread.get("id"),
                    "isResolved": False,
                    "isOutdated": bool(thread.get("isOutdated", False)),
                    "is_copilot_thread": bool(copilot_comments),
                    "path": thread.get("path"),
                    "line": thread.get("line"),
                    "author": (primary_author or {}).get("login"),
                    "author_type": (primary_author or {}).get("__typename"),
                    "body": primary.get("body") or "" if isinstance(primary, dict) else "",
                    "created_at": primary.get("createdAt") if isinstance(primary, dict) else None,
                    "commit_sha": head_sha,
                }
            )

        pagination_overflow = reviews_has_next or threads_has_next or comments_has_next
        if pagination_overflow:
            return {
                "review_found": True,
                "pagination_overflow": True,
                "reason": PAGINATION_OVERFLOW_REASON,
                "head_sha": head_sha,
                "reviewer": (
                    str((latest_review.get("author") or {}).get("login") or COPILOT_REVIEWER_LOGINS[0])
                    if latest_review is not None
                    else COPILOT_REVIEWER_LOGINS[0]
                ),
                "review_state": str(latest_review.get("state") or "UNKNOWN").upper() if latest_review else "UNKNOWN",
                "review_body": str(latest_review.get("body") or "") if latest_review else "",
                "submitted_at": latest_review.get("submittedAt") if latest_review else None,
                "blocking_body_detected": False,
                "copilot_approved": False,
                "ci_state": ci_state,
                "ci_passed": ci_passed,
                "ci_pending": ci_pending,
                "unresolved_threads": unresolved_threads,
            }

        if latest_review is None:
            return {
                "review_found": False,
                "pagination_overflow": False,
                "reason": None,
                "head_sha": head_sha,
                "ci_state": ci_state,
                "ci_passed": ci_passed,
                "ci_pending": ci_pending,
                "unresolved_threads": unresolved_threads,
            }

        review_state = str(latest_review.get("state") or "COMMENTED").upper()
        review_body = str(latest_review.get("body") or "")
        reviewer_login = str((latest_review.get("author") or {}).get("login") or COPILOT_REVIEWER_LOGINS[0])
        blocking = has_blocking_markers(review_body)

        if review_state == "APPROVED" and len(unresolved_threads) == 0:
            copilot_approved = True
        elif review_state == "COMMENTED" and len(unresolved_threads) == 0 and not blocking:
            copilot_approved = True
        else:
            copilot_approved = False

        return {
            "review_found": True,
            "pagination_overflow": False,
            "reason": None,
            "head_sha": head_sha,
            "reviewer": reviewer_login,
            "review_state": review_state,
            "review_body": review_body,
            "submitted_at": latest_review.get("submittedAt"),
            "blocking_body_detected": blocking,
            "copilot_approved": copilot_approved,
            "ci_state": ci_state,
            "ci_passed": ci_passed,
            "ci_pending": ci_pending,
            "unresolved_threads": unresolved_threads,
        }

    def wait_review(
        self,
        *,
        timeout_sec: int = 300,
        poll_sec: int = 15,
    ) -> tuple[dict[str, Any], int]:
        run_id, state, run_dir = self._load_state()
        if not self.live:
            return self._wait_review_dry_run(run_id, state, run_dir)

        name_with_owner = self._ensure_live_repo_guard()
        owner, repo = self._split_owner_repo(name_with_owner)
        pr_number = self._resolve_pr_number(state)
        fallback_sha = self._head_sha()

        deadline = time.monotonic() + max(0, timeout_sec)
        evaluation: dict[str, Any] | None = None
        while True:
            pr_node = self._query_live_pr_review(owner, repo, pr_number)
            evaluation = self._evaluate_live_pr_node(pr_node, fallback_sha)
            if evaluation["review_found"]:
                # If Copilot approved but CI is still pending and time remains, keep polling briefly.
                if evaluation["copilot_approved"] and evaluation["ci_pending"]:
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        self.sleep_fn(min(poll_sec, remaining))
                        continue
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SwfPrError(
                    f"Timed out after {timeout_sec}s waiting for Remote Copilot review on PR #{pr_number} ({evaluation['head_sha']}).",
                    exit_code=EXIT_ERROR,
                )
            self.sleep_fn(min(poll_sec, remaining))

        assert evaluation is not None
        pr_dir = run_dir / "pr"
        round_num, round_file = _next_round_file(pr_dir)
        head_sha = evaluation["head_sha"]
        pagination_overflow = bool(evaluation.get("pagination_overflow", False))
        reason = evaluation.get("reason")
        copilot_approved = bool(evaluation["copilot_approved"]) and not pagination_overflow
        ci_passed = bool(evaluation["ci_passed"])
        unresolved = evaluation["unresolved_threads"]

        round_payload: dict[str, Any] = {
            "round": round_num,
            "mode": "live",
            "timestamp": utc_now(),
            "pr_number": pr_number,
            "head_sha": head_sha,
            "reviewer": evaluation["reviewer"],
            "review_state": evaluation["review_state"],
            "review_body": evaluation["review_body"],
            "submitted_at": evaluation["submitted_at"],
            "blocking_body_detected": evaluation["blocking_body_detected"],
            "pagination_overflow": pagination_overflow,
            "reason": reason,
            "copilot_approved": copilot_approved,
            "approved_sha": head_sha if copilot_approved else None,
            "ci_state": evaluation["ci_state"],
            "ci_passed": ci_passed,
            "unresolved_threads": len(unresolved),
            "actionable_threads": unresolved,
        }
        swf_ctl.atomic_write_json(round_file, round_payload)

        self._record_pr(
            run_id,
            head_sha=head_sha,
            approved_sha=head_sha if copilot_approved else None,
            review_evidence_file=str(round_file),
            copilot_approved=copilot_approved,
            copilot_changes_requested=not copilot_approved,
            unresolved_threads=len(unresolved),
            ci_passed=ci_passed,
            ci_failed=not ci_passed,
        )

        if pagination_overflow:
            exit_code = EXIT_GATE_REFUSED
        else:
            exit_code = EXIT_OK if copilot_approved else EXIT_ACTIONABLE_REVIEW_COMMENTS
        result = {
            "ok": copilot_approved,
            "exit_code": exit_code,
            "action": "wait-review",
            "run_id": run_id,
            "round_file": str(round_file),
            **round_payload,
        }
        return result, exit_code

    def resolve_threads(
        self,
        *,
        thread_ids: list[str],
        reason: str = "fixed",
    ) -> tuple[dict[str, Any], int]:
        cleaned_ids: list[str] = []
        for raw in thread_ids:
            for item in raw.split(","):
                tid = item.strip()
                if tid and tid not in cleaned_ids:
                    cleaned_ids.append(tid)
        if not cleaned_ids:
            raise SwfPrError("At least one thread ID must be provided via --thread-ids.", exit_code=EXIT_ERROR)

        if reason not in {"fixed", "wont-fix"}:
            raise SwfPrError(f"Invalid --reason '{reason}'. Expected 'fixed' or 'wont-fix'.", exit_code=EXIT_ERROR)

        run_id, state, run_dir = self._load_state()
        head_sha = self._head_sha()

        if not self.live:
            mock_state = self._load_mock_state(run_dir)
            threads: list[dict[str, Any]] = list(mock_state.get("threads", []))
            by_id = {str(t.get("id")): t for t in threads}
            missing = [tid for tid in cleaned_ids if tid not in by_id]
            if missing:
                raise SwfPrError(f"Unknown mock thread ID(s): {', '.join(missing)}", exit_code=EXIT_ERROR)

            if reason != "wont-fix":
                for tid in cleaned_ids:
                    thread_sha = by_id[tid].get("commit_sha") or mock_state.get("last_review_sha")
                    if thread_sha and head_sha == thread_sha:
                        raise SwfPrError(
                            f"Refusing to resolve thread '{tid}': HEAD SHA ({head_sha}) has not advanced since review "
                            f"commit ({thread_sha}). Commit your fix first or pass --reason wont-fix.",
                            exit_code=EXIT_GATE_REFUSED,
                        )

            for tid in cleaned_ids:
                by_id[tid]["isResolved"] = True
                by_id[tid]["resolution_reason"] = reason
                by_id[tid]["resolved_sha"] = head_sha
                by_id[tid]["resolved_at"] = utc_now()

            unresolved_count = sum(1 for t in threads if not t.get("isResolved"))
            mock_state["threads"] = threads
            mock_state["head_sha"] = head_sha
            mock_state["updated_at"] = utc_now()
            self._save_mock_state(run_dir, mock_state)

            self._record_pr(run_id, head_sha=head_sha, unresolved_threads=unresolved_count)
            return (
                {
                    "ok": True,
                    "mode": "dry-run",
                    "action": "resolve-threads",
                    "run_id": run_id,
                    "resolved_thread_ids": cleaned_ids,
                    "reason": reason,
                    "head_sha": head_sha,
                    "unresolved_threads": unresolved_count,
                },
                EXIT_OK,
            )

        name_with_owner = self._ensure_live_repo_guard()
        owner, repo = self._split_owner_repo(name_with_owner)
        pr_number = self._resolve_pr_number(state)

        if reason != "wont-fix":
            evidence_file = (state.get("pr") or {}).get("review_evidence_file")
            if isinstance(evidence_file, str) and Path(evidence_file).is_file():
                try:
                    ev = json.loads(Path(evidence_file).read_text(encoding="utf-8"))
                    review_sha = ev.get("head_sha")
                    if review_sha and head_sha == review_sha:
                        raise SwfPrError(
                            f"Refusing to resolve thread(s): HEAD SHA ({head_sha}) has not advanced since review "
                            f"commit ({review_sha}). Commit your fix first or pass --reason wont-fix.",
                            exit_code=EXIT_GATE_REFUSED,
                        )
                except (OSError, json.JSONDecodeError):
                    pass

        for tid in cleaned_ids:
            proc = self._run_cmd(
                [
                    "gh",
                    "api",
                    "graphql",
                    "-f",
                    f"query={RESOLVE_THREAD_GRAPHQL}",
                    "-f",
                    f"threadId={tid}",
                ],
                check=True,
            )
            try:
                data = json.loads(proc.stdout)
                is_resolved = (
                    data.get("data", {})
                    .get("resolveReviewThread", {})
                    .get("thread", {})
                    .get("isResolved")
                )
                if is_resolved is False:
                    raise SwfPrError(f"GitHub did not mark thread '{tid}' as resolved.", exit_code=EXIT_ERROR)
            except json.JSONDecodeError:
                pass

        # Refresh unresolved threads count from GraphQL.
        pr_node = self._query_live_pr_review(owner, repo, pr_number)
        evaluation = self._evaluate_live_pr_node(pr_node, head_sha)
        unresolved_count = len(evaluation["unresolved_threads"])

        self._record_pr(run_id, head_sha=head_sha, unresolved_threads=unresolved_count)
        return (
            {
                "ok": True,
                "mode": "live",
                "action": "resolve-threads",
                "run_id": run_id,
                "pr_number": pr_number,
                "resolved_thread_ids": cleaned_ids,
                "reason": reason,
                "head_sha": head_sha,
                "unresolved_threads": unresolved_count,
            },
            EXIT_OK,
        )

    def _verify_merge_gates(self, state: dict[str, Any], current_head: str) -> list[str]:
        unmet: list[str] = []
        milestones = state.get("milestones", [])
        if not state.get("playbook_valid") or not milestones or any(m.get("phase") != "done" for m in milestones):
            unmet.append("all milestones must be in phase 'done'")
        pr = state.get("pr") or {}
        if pr.get("copilot_approved") is not True:
            unmet.append("pr.copilot_approved must be true")
        if int(pr.get("unresolved_threads", 0)) != 0:
            unmet.append(f"pr.unresolved_threads must be 0 (got {pr.get('unresolved_threads')})")
        if pr.get("ci_passed") is not True:
            unmet.append("pr.ci_passed must be true")
        head_sha = pr.get("head_sha")
        approved_sha = pr.get("approved_sha")
        if not (isinstance(head_sha, str) and head_sha.strip() and isinstance(approved_sha, str) and approved_sha.strip()):
            unmet.append("both pr.head_sha and pr.approved_sha must be recorded before merge")
        elif head_sha != approved_sha:
            unmet.append(f"approval SHA mismatch (head_sha={head_sha}, approved_sha={approved_sha})")
        elif current_head != approved_sha:
            unmet.append(f"local HEAD ({current_head}) differs from approved_sha ({approved_sha})")
        return unmet

    def merge(self, *, method: str = "squash") -> tuple[dict[str, Any], int]:
        if method not in {"squash", "merge", "rebase"}:
            raise SwfPrError(f"Invalid --method '{method}'. Expected squash, merge, or rebase.", exit_code=EXIT_ERROR)

        run_id, state, run_dir = self._load_state()
        head_sha = self._head_sha()
        unmet = self._verify_merge_gates(state, head_sha)
        if unmet:
            return (
                {
                    "ok": False,
                    "action": "merge",
                    "run_id": run_id,
                    "error": "Merge gate refused: " + "; ".join(unmet),
                    "unmet_gates": unmet,
                },
                EXIT_GATE_REFUSED,
            )

        pr = state.get("pr") or {}
        pr_number = self._resolve_pr_number(state)

        if self.live:
            self._ensure_live_repo_guard()
            approved_sha = str(pr.get("approved_sha") or "").strip()
            self._run_cmd(
                [
                    "gh",
                    "pr",
                    "merge",
                    str(pr_number),
                    f"--{method}",
                    "--match-head-commit",
                    approved_sha,
                    "--delete-branch",
                ],
                check=True,
            )
            record_payload, rc = self._record_pr(run_id, merged=True)
            if rc != EXIT_OK:
                return record_payload, rc
            return (
                {
                    "ok": True,
                    "mode": "live",
                    "action": "merge",
                    "run_id": run_id,
                    "pr_number": pr_number,
                    "url": pr.get("url"),
                    "branch": state.get("branch"),
                    "base": self.base,
                    "method": method,
                    "approved_sha": pr.get("approved_sha"),
                    "merged": True,
                    "status": "merged",
                },
                EXIT_OK,
            )

        # Dry-run: perform real git merge into bare remote base branch.
        branch = str(state.get("branch") or self._ensure_safe_feature_branch())
        remote_name, bare_path = self._resolve_dry_run_remote(run_dir)
        # Ensure branch is pushed on bare remote.
        self._run_cmd(["git", "push", "-u", remote_name, branch], check=True)

        mock_dir = self._mock_dir_for(run_dir)
        merge_repo = mock_dir / "_merge_repo"
        if merge_repo.exists():
            shutil.rmtree(merge_repo)

        try:
            self._run_cmd(["git", "clone", str(bare_path), str(merge_repo)], cwd=mock_dir, check=True)
            self._run_cmd(["git", "config", "user.name", "SWF Merge Engine"], cwd=merge_repo, check=True)
            self._run_cmd(["git", "config", "user.email", "swf-merge@local.invalid"], cwd=merge_repo, check=True)
            self._run_cmd(["git", "checkout", "-B", self.base, f"origin/{self.base}"], cwd=merge_repo, check=True)

            if method == "squash":
                self._run_cmd(["git", "merge", "--squash", f"origin/{branch}"], cwd=merge_repo, check=True)
                self._run_cmd(
                    ["git", "commit", "-m", f"Merge PR #{pr_number}: {branch} (squash)"],
                    cwd=merge_repo,
                    check=True,
                )
            elif method == "merge":
                self._run_cmd(
                    ["git", "merge", "--no-ff", f"origin/{branch}", "-m", f"Merge PR #{pr_number}: {branch}"],
                    cwd=merge_repo,
                    check=True,
                )
            else:  # rebase
                ff_proc = self._run_cmd(["git", "merge", "--ff-only", f"origin/{branch}"], cwd=merge_repo)
                if ff_proc.returncode != 0:
                    self._run_cmd(["git", "checkout", "-B", branch, f"origin/{branch}"], cwd=merge_repo, check=True)
                    self._run_cmd(["git", "rebase", f"origin/{self.base}"], cwd=merge_repo, check=True)
                    self._run_cmd(["git", "checkout", self.base], cwd=merge_repo, check=True)
                    self._run_cmd(["git", "merge", "--ff-only", branch], cwd=merge_repo, check=True)

            self._run_cmd(["git", "push", "origin", self.base], cwd=merge_repo, check=True)
            merge_sha = self._run_cmd(["git", "rev-parse", "HEAD"], cwd=merge_repo, check=True).stdout.strip()
        finally:
            if merge_repo.exists():
                shutil.rmtree(merge_repo, ignore_errors=True)

        mock_state = self._load_mock_state(run_dir)
        mock_state["merged"] = True
        mock_state["merge_method"] = method
        mock_state["merge_sha"] = merge_sha
        mock_state["merged_at"] = utc_now()
        self._save_mock_state(run_dir, mock_state)

        record_payload, rc = self._record_pr(run_id, merged=True)
        if rc != EXIT_OK:
            return record_payload, rc

        return (
            {
                "ok": True,
                "mode": "dry-run",
                "action": "merge",
                "run_id": run_id,
                "pr_number": pr_number,
                "url": pr.get("url"),
                "branch": branch,
                "base": self.base,
                "method": method,
                "bare_remote_path": str(bare_path),
                "approved_sha": pr.get("approved_sha"),
                "merge_sha": merge_sha,
                "merged": True,
                "status": "merged",
            },
            EXIT_OK,
        )

    def gate_cycle(
        self,
        *,
        title: str | None = None,
        body: str | None = None,
        body_file: str | None = None,
        timeout_sec: int = 300,
        poll_sec: int = 15,
        method: str = "squash",
        no_merge: bool = False,
    ) -> tuple[dict[str, Any], int]:
        push_res, push_rc = self.push()
        if push_rc != EXIT_OK:
            return push_res, push_rc

        pr_res, pr_rc = self.open_pr(title=title, body=body, body_file=body_file)
        if pr_rc != EXIT_OK:
            return pr_res, pr_rc

        req_res, req_rc = self.request_review()
        if req_rc != EXIT_OK:
            return req_res, req_rc

        wait_res, wait_rc = self.wait_review(timeout_sec=timeout_sec, poll_sec=poll_sec)
        if wait_rc != EXIT_OK:
            return (
                {
                    "ok": False,
                    "action": "gate-cycle",
                    "exit_code": wait_rc,
                    "stage": "wait-review",
                    "push": push_res,
                    "open_pr": pr_res,
                    "request_review": req_res,
                    "wait_review": wait_res,
                    "round_file": wait_res.get("round_file"),
                    "actionable_threads": wait_res.get("actionable_threads", []),
                },
                wait_rc,
            )

        if not wait_res.get("ci_passed"):
            return (
                {
                    "ok": False,
                    "action": "gate-cycle",
                    "exit_code": EXIT_GATE_REFUSED,
                    "stage": "ci-check",
                    "error": "Remote Copilot approved, but CI checks have not passed.",
                    "wait_review": wait_res,
                },
                EXIT_GATE_REFUSED,
            )

        if no_merge:
            return (
                {
                    "ok": True,
                    "action": "gate-cycle",
                    "merged": False,
                    "push": push_res,
                    "open_pr": pr_res,
                    "request_review": req_res,
                    "wait_review": wait_res,
                },
                EXIT_OK,
            )

        merge_res, merge_rc = self.merge(method=method)
        return (
            {
                "ok": merge_rc == EXIT_OK,
                "action": "gate-cycle",
                "push": push_res,
                "open_pr": pr_res,
                "request_review": req_res,
                "wait_review": wait_res,
                "merge": merge_res,
                "merged": bool(merge_res.get("merged", False)),
            },
            merge_rc,
        )


def build_parser() -> argparse.ArgumentParser:
    top_common = argparse.ArgumentParser(add_help=False)
    top_common.add_argument("--repo", default=None, help="Target repository root")
    top_common.add_argument("--run-id", dest="run_id", default=None, help="Explicit SWF run ID")
    top_common.add_argument("--json", dest="as_json", action="store_true", default=True, help="Emit JSON output (default)")
    mode_group = top_common.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", dest="live", action="store_false", default=False, help="Safe local bare-git + simulated review mode (default)")
    mode_group.add_argument("--live", dest="live", action="store_true", help="Run real GitHub PR / Copilot review commands")
    top_common.add_argument("--mock-dir", default=None, help="Directory for dry-run bare remote and mock_pr_state.json")
    top_common.add_argument(
        "--mock-scenario",
        choices=["clean", "two_round", "custom"],
        default="two_round",
        help="Deterministic dry-run review scenario (default: two_round)",
    )
    top_common.add_argument("--allow-live-repo", default=None, help="Required owner/repo safety guard for --live mode")
    top_common.add_argument("--base", default="main", help="Base branch for PR/merge (default: main)")
    top_common.add_argument("--remote", default=None, help="Git remote name override")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--repo", default=argparse.SUPPRESS)
    sub_common.add_argument("--run-id", dest="run_id", default=argparse.SUPPRESS)
    sub_common.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS)
    sub_mode = sub_common.add_mutually_exclusive_group()
    sub_mode.add_argument("--dry-run", dest="live", action="store_false", default=argparse.SUPPRESS)
    sub_mode.add_argument("--live", dest="live", action="store_true", default=argparse.SUPPRESS)
    sub_common.add_argument("--mock-dir", default=argparse.SUPPRESS)
    sub_common.add_argument("--mock-scenario", choices=["clean", "two_round", "custom"], default=argparse.SUPPRESS)
    sub_common.add_argument("--allow-live-repo", default=argparse.SUPPRESS)
    sub_common.add_argument("--base", default=argparse.SUPPRESS)
    sub_common.add_argument("--remote", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="swf_pr.py",
        description="SWF Stage 4 PR + Remote Copilot Review + Fix/Merge Engine.",
        parents=[top_common],
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("push", parents=[sub_common], help="Push feature branch to remote")

    p_open = subparsers.add_parser("open-pr", parents=[sub_common], help="Open or reuse PR for current feature branch")
    p_open.add_argument("--title", default=None, help="Pull request title")
    p_open.add_argument("--body", default=None, help="Inline PR description text")
    p_open.add_argument("--body-file", default=None, help="Path to PR description Markdown file")

    subparsers.add_parser("request-review", parents=[sub_common], help="Request Remote GitHub Copilot PR review")

    p_wait = subparsers.add_parser("wait-review", parents=[sub_common], help="Wait for Remote GitHub Copilot review & CI status")
    p_wait.add_argument("--timeout-sec", type=int, default=300, help="Polling timeout in seconds (default: 300)")
    p_wait.add_argument("--poll-sec", type=int, default=15, help="Poll interval in seconds (default: 15)")

    p_res = subparsers.add_parser("resolve-threads", parents=[sub_common], help="Resolve addressed Copilot review threads")
    p_res.add_argument("--thread-ids", nargs="+", required=True, help="Thread ID(s), comma- or space-separated")
    p_res.add_argument("--reason", choices=["fixed", "wont-fix"], default="fixed", help="Resolution reason (default: fixed)")

    p_merge = subparsers.add_parser("merge", parents=[sub_common], help="Verify merge gates and merge PR")
    p_merge.add_argument("--method", choices=["squash", "merge", "rebase"], default="squash", help="Merge strategy")

    p_gate = subparsers.add_parser("gate-cycle", parents=[sub_common], help="Run push -> open-pr -> request-review -> wait-review -> merge")
    p_gate.add_argument("--title", default=None, help="Pull request title")
    p_gate.add_argument("--body", default=None, help="Inline PR description text")
    p_gate.add_argument("--body-file", default=None, help="Path to PR description Markdown file")
    p_gate.add_argument("--timeout-sec", type=int, default=300, help="Polling timeout in seconds")
    p_gate.add_argument("--poll-sec", type=int, default=15, help="Poll interval in seconds")
    p_gate.add_argument("--method", choices=["squash", "merge", "rebase"], default="squash", help="Merge strategy")
    p_gate.add_argument("--no-merge", action="store_true", help="Stop after approval without merging")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    runner: CommandRunner | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        repo_root = swf_ctl.resolve_repo_root(args.repo, active_lookup=True)
        engine = SwfPrEngine(
            repo_root=repo_root,
            run_id=args.run_id,
            live=bool(args.live),
            mock_dir=Path(args.mock_dir) if args.mock_dir else None,
            mock_scenario=args.mock_scenario,
            allow_live_repo=args.allow_live_repo,
            base=args.base,
            remote=args.remote,
            runner=runner,
            sleep_fn=sleep_fn,
        )

        if args.command == "push":
            payload, rc = engine.push()
        elif args.command == "open-pr":
            payload, rc = engine.open_pr(title=args.title, body=args.body, body_file=args.body_file)
        elif args.command == "request-review":
            payload, rc = engine.request_review()
        elif args.command == "wait-review":
            payload, rc = engine.wait_review(timeout_sec=args.timeout_sec, poll_sec=args.poll_sec)
        elif args.command == "resolve-threads":
            payload, rc = engine.resolve_threads(thread_ids=args.thread_ids, reason=args.reason)
        elif args.command == "merge":
            payload, rc = engine.merge(method=args.method)
        elif args.command == "gate-cycle":
            payload, rc = engine.gate_cycle(
                title=args.title,
                body=args.body,
                body_file=args.body_file,
                timeout_sec=args.timeout_sec,
                poll_sec=args.poll_sec,
                method=args.method,
                no_merge=bool(args.no_merge),
            )
        else:
            raise SwfPrError(f"Unsupported command: {args.command}", exit_code=EXIT_ERROR)
    except SwfPrError as exc:
        print(json.dumps({"ok": False, "error": exc.message, "exit_code": exc.exit_code, **exc.details}, indent=2))
        return exc.exit_code
    except swf_ctl.SwfError as exc:
        print(json.dumps({"ok": False, "error": exc.message, "exit_code": exc.exit_code, **exc.details}, indent=2))
        return exc.exit_code
    except OSError as exc:
        print(json.dumps({"ok": False, "error": f"I/O error: {exc}", "exit_code": EXIT_ERROR}, indent=2))
        return EXIT_ERROR

    print(json.dumps(payload, indent=2))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
