#!/usr/bin/env python3
"""SWF control plane: playbook validation, run state management, and lifecycle transitions."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl as _fcntl
except ImportError:  # Windows fallback
    _fcntl = None  # type: ignore[assignment]
    import msvcrt as _msvcrt
else:
    _msvcrt = None  # type: ignore[assignment]

SCHEMA_VERSION = "1.0"
SWF_ROOT = Path(__file__).resolve().parent.parent
MAX_TOKEN_BUDGET = 200_000
DEFAULT_MIN_MILESTONES = 2
DEFAULT_MAX_MILESTONES = 8
LARGE_MIN_MILESTONES = 1
LARGE_MAX_MILESTONES = 20
MIN_SECTION_CHARS = 20
PROTECTED_BRANCHES = {"main", "master", "HEAD"}
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
VALID_PHASES = {"pending", "build", "review", "test", "replan", "fix_build", "done", "halted"}


class SwfError(Exception):
    """Structured CLI error with an explicit exit code."""

    def __init__(self, message: str, exit_code: int = 1, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.exit_code = exit_code
        self.details = details or {}


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text using a temp file in the target's parent directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=False) + "\n")


def slugify_issue(issue_ref: str) -> str:
    raw = issue_ref.strip()
    issue_match = re.fullmatch(r"#(\d+)", raw)
    if issue_match:
        return f"issue-{issue_match.group(1)}"
    issue_word = re.fullmatch(r"(?i)issue[\s#-]*(\d+)", raw)
    if issue_word:
        return f"issue-{issue_word.group(1)}"
    slug = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:40].strip("-")
    return slug or "run"


def get_swf_bundle_root() -> Path:
    env_root = os.environ.get("SWF_BUNDLE_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return SWF_ROOT


@contextmanager
def state_lock(repo_root: Path) -> Iterator[None]:
    """Acquire an exclusive advisory lock around repo state read-modify-write operations."""
    lock_path = repo_root / ".swf" / ".state.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        if _fcntl is not None:
            _fcntl.flock(lock_file.fileno(), _fcntl.LOCK_EX)
            try:
                yield
            finally:
                _fcntl.flock(lock_file.fileno(), _fcntl.LOCK_UN)
        else:
            lock_file.seek(0)
            _msvcrt.locking(lock_file.fileno(), _msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                _msvcrt.locking(lock_file.fileno(), _msvcrt.LK_UNLCK, 1)


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not run_id or ".." in run_id or not RUN_ID_RE.fullmatch(run_id):
        raise SwfError(
            f"Invalid run_id {run_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ and must not contain '..'.",
            exit_code=1,
        )
    return run_id


def validate_branch_name(branch: str) -> str:
    if not isinstance(branch, str) or not branch:
        raise SwfError("Branch name must be non-empty.", exit_code=1)
    if branch in PROTECTED_BRANCHES:
        raise SwfError(
            f"Refusing to use protected or reserved branch '{branch}'. Use a feature branch such as 'swf/<slug>'.",
            exit_code=1,
        )
    if branch.startswith("-"):
        raise SwfError(f"Invalid branch name '{branch}': must not start with '-'.", exit_code=1)
    if ".." in branch or ":" in branch:
        raise SwfError(f"Invalid branch name '{branch}': must not contain '..' or ':'.", exit_code=1)
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in branch):
        raise SwfError(
            f"Invalid branch name {branch!r}: must not contain whitespace or control characters.",
            exit_code=1,
        )
    proc = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or proc.stdout.strip() != branch:
        detail = proc.stderr.strip() or "failed git check-ref-format --branch"
        raise SwfError(f"Invalid branch name '{branch}': {detail}.", exit_code=1)
    return branch


def read_current_target(swf_root: Path | None = None) -> dict[str, Any] | None:
    bundle_root = swf_root if swf_root is not None else get_swf_bundle_root()
    pointer = bundle_root / ".swf" / "current_target.json"
    if not pointer.is_file():
        return None
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("active") is False:
        return None
    raw_run_id = data.get("run_id")
    if raw_run_id is not None:
        if not isinstance(raw_run_id, str):
            raise SwfError("Invalid run_id in current_target.json: must be a string.", exit_code=1)
        validate_run_id(raw_run_id)
    repo_root = data.get("repo_root")
    if isinstance(repo_root, str) and repo_root.strip():
        candidate = Path(repo_root).resolve()
        if candidate.exists():
            return {"repo_root": str(candidate), "run_id": raw_run_id}
    return None


def clear_current_target_if_matches(repo_root: Path, run_id: str, swf_root: Path | None = None) -> None:
    bundle_root = swf_root if swf_root is not None else get_swf_bundle_root()
    pointer = bundle_root / ".swf" / "current_target.json"
    if not pointer.is_file():
        return
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    pointer_repo = data.get("repo_root")
    pointer_run = data.get("run_id")
    if (
        isinstance(pointer_repo, str)
        and Path(pointer_repo).resolve() == repo_root.resolve()
        and pointer_run == run_id
    ):
        try:
            pointer.unlink()
        except OSError:
            pass


def resolve_repo_root(
    repo_arg: str | None,
    *,
    active_lookup: bool = True,
    swf_root: Path | None = None,
) -> Path:
    """Resolve target repository root according to SWF precedence rules."""
    if repo_arg:
        return Path(repo_arg).expanduser().resolve()

    env_repo = os.environ.get("SWF_TARGET_REPO", "").strip()
    if env_repo:
        return Path(env_repo).expanduser().resolve()

    cwd = Path.cwd().resolve()

    if (cwd / ".swf" / "current_run").is_file():
        return cwd

    if active_lookup:
        target = read_current_target(swf_root)
        if target is not None:
            return Path(target["repo_root"]).resolve()

    bundle_root = swf_root if swf_root is not None else get_swf_bundle_root()
    if cwd == bundle_root.resolve() and not (cwd / ".git").exists() and (cwd / "AccessHub" / ".git").exists():
        return (cwd / "AccessHub").resolve()

    return cwd


def run_dir_for(repo_root: Path, run_id: str) -> Path:
    valid_id = validate_run_id(run_id)
    runs_root = (repo_root / ".swf" / "runs").resolve()
    candidate = (runs_root / valid_id).resolve()
    if not candidate.is_relative_to(runs_root) or candidate == runs_root:
        raise SwfError(
            f"Invalid run_id {run_id!r}: resolved path escapes {runs_root}.",
            exit_code=1,
        )
    return candidate


def state_path_for(repo_root: Path, run_id: str) -> Path:
    return run_dir_for(repo_root, run_id) / "state.json"


def resolve_run_id(repo_root: Path, run_id_arg: str | None) -> str:
    if run_id_arg is not None:
        return validate_run_id(run_id_arg)
    current_file = repo_root / ".swf" / "current_run"
    if current_file.is_file():
        try:
            value = current_file.read_text(encoding="utf-8").strip("\r\n")
        except (OSError, UnicodeDecodeError) as exc:
            raise SwfError(f"Failed to read active run file {current_file}: {exc}", exit_code=1) from exc
        if value:
            return validate_run_id(value)
    raise SwfError(
        f"No active SWF run found in {repo_root}. Run `swf_ctl.py init --issue <ref>` first or pass --run-id.",
        exit_code=1,
    )


def _reject_json_constant(constant: str) -> Any:
    raise SwfError(f"Invalid JSON numeric constant: {constant}", exit_code=1)


def validate_optional_file(raw_path: str | None, flag_name: str) -> str | None:
    if raw_path is None:
        return None
    resolved = Path(raw_path).expanduser().resolve()
    if not resolved.exists():
        raise SwfError(f"{flag_name} does not exist: {resolved}", exit_code=1)
    if not resolved.is_file():
        raise SwfError(f"{flag_name} must be a regular file: {resolved}", exit_code=1)
    return str(resolved)


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_state_schema(state: Any, path: Path) -> None:
    if not isinstance(state, dict):
        raise SwfError(f"Invalid state file {path}: root must be a JSON object.", exit_code=1)

    current_milestone = state.get("current_milestone")
    if current_milestone is not None and not _is_strict_int(current_milestone):
        raise SwfError(
            f"Invalid state file {path}: 'current_milestone' must be an integer or null.",
            exit_code=1,
        )

    if "max_fix_attempts" in state and state["max_fix_attempts"] is not None:
        if not _is_strict_int(state["max_fix_attempts"]) or state["max_fix_attempts"] <= 0:
            raise SwfError(
                f"Invalid state file {path}: 'max_fix_attempts' must be a positive integer.",
                exit_code=1,
            )

    milestones = state.get("milestones")
    if not isinstance(milestones, list) or not all(isinstance(item, dict) for item in milestones):
        raise SwfError(f"Invalid state file {path}: 'milestones' must be a list of JSON objects.", exit_code=1)

    for idx, m in enumerate(milestones):
        if "id" not in m or not _is_strict_int(m["id"]):
            raise SwfError(f"Invalid state file {path}: milestones[{idx}].id must be an integer.", exit_code=1)
        phase = m.get("phase")
        if not isinstance(phase, str) or phase not in VALID_PHASES:
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].phase must be one of {sorted(VALID_PHASES)}.",
                exit_code=1,
            )
        fix_attempts = m.get("fix_attempts")
        if not _is_strict_int(fix_attempts) or fix_attempts < 0:
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].fix_attempts must be an integer >= 0.",
                exit_code=1,
            )
        token_budget = m.get("token_budget")
        if not _is_strict_int(token_budget):
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].token_budget must be an integer.",
                exit_code=1,
            )
        est_minutes = m.get("estimated_minutes")
        if (
            isinstance(est_minutes, bool)
            or not isinstance(est_minutes, (int, float))
            or not math.isfinite(est_minutes)
        ):
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].estimated_minutes must be a finite number.",
                exit_code=1,
            )
        if not isinstance(m.get("requires_review_after_fix"), bool):
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].requires_review_after_fix must be a boolean.",
                exit_code=1,
            )
        if "artifacts" in m and not isinstance(m["artifacts"], dict):
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].artifacts must be a JSON object.",
                exit_code=1,
            )
        if "remediation_plans" in m and not isinstance(m["remediation_plans"], list):
            raise SwfError(
                f"Invalid state file {path}: milestones[{idx}].remediation_plans must be a list.",
                exit_code=1,
            )

    pr = state.get("pr")
    if not isinstance(pr, dict):
        raise SwfError(f"Invalid state file {path}: 'pr' must be a JSON object.", exit_code=1)
    if "unresolved_threads" in pr and pr["unresolved_threads"] is not None:
        if not _is_strict_int(pr["unresolved_threads"]) or pr["unresolved_threads"] < 0:
            raise SwfError(
                f"Invalid state file {path}: pr.unresolved_threads must be an integer >= 0.",
                exit_code=1,
            )
    if "review_rounds" in pr and pr["review_rounds"] is not None:
        if not _is_strict_int(pr["review_rounds"]) or pr["review_rounds"] < 0:
            raise SwfError(
                f"Invalid state file {path}: pr.review_rounds must be an integer >= 0.",
                exit_code=1,
            )
    for bool_field in ("copilot_review_requested", "copilot_approved", "ci_passed", "merged"):
        if bool_field in pr and not isinstance(pr[bool_field], bool):
            raise SwfError(
                f"Invalid state file {path}: pr.{bool_field} must be a boolean.",
                exit_code=1,
            )

    if "history" in state and not isinstance(state["history"], list):
        raise SwfError(f"Invalid state file {path}: 'history' must be a list.", exit_code=1)


def load_state(repo_root: Path, run_id_arg: str | None) -> tuple[str, dict[str, Any]]:
    run_id = resolve_run_id(repo_root, run_id_arg)
    path = state_path_for(repo_root, run_id)
    if not path.is_file():
        raise SwfError(f"State file not found for run '{run_id}': {path}", exit_code=1)
    try:
        state = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SwfError(f"Failed to read state file {path}: {exc}", exit_code=1) from exc
    _validate_state_schema(state, path)
    return run_id, state


def save_state(repo_root: Path, run_id: str, state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now()
    atomic_write_json(state_path_for(repo_root, run_id), state)


def append_history(state: dict[str, Any], event: str, details: dict[str, Any] | None = None) -> None:
    history = state.setdefault("history", [])
    if not isinstance(history, list):
        history = []
        state["history"] = history
    entry: dict[str, Any] = {"timestamp": utc_now(), "event": event}
    if details:
        entry["details"] = details
    history.append(entry)


def parse_token_budget(value: Any) -> int | None:
    """Parse token budget from int, float, or natural text like '125,000' or '150K'."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value)) if math.isfinite(value) else None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    # Detect explicit negative numbers first so they fail validation rather than stripping '-'.
    neg_match = re.search(r"(?<![A-Za-z0-9])-\s*(\d[\d, _\u00a0\u202f]*(?:\.\d+)?)\s*([kKmM])?\b", text)
    if neg_match and not re.search(r"(?m)^\s*-\s+`?\d", text[: neg_match.start() + 3]):
        # Distinguish markdown list bullet "- `125,000`" from negative number "-5000".
        if re.search(r"(?:^|[\s`(:=])-\d", text):
            return -1

    # Match the first numeric token quantity (e.g. `125,000`, `100 000`, `100_000`, 150K, 125.5k, 0.15M).
    match = re.search(
        r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{3})+|\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{1,3}(?:_\d{3})+|\d+(?:\.\d+)?)\s*([kKmM])?(?![A-Za-z0-9])",
        text,
    )
    if not match:
        return None
    num_str = re.sub(r"[,\s_]", "", match.group(1))
    suffix = (match.group(2) or "").lower()
    try:
        num = float(num_str)
    except ValueError:
        return None
    if not math.isfinite(num):
        return None
    if suffix == "k":
        num *= 1_000
    elif suffix == "m":
        num *= 1_000_000
    if not math.isfinite(num):
        return None
    return int(round(num))


def _parse_duration_minutes(text: str) -> int | None:
    """Parse a single duration expression like '22 min', '45m', '1.5h', '1h 30m', or '22'."""
    cleaned = text.strip().strip("`")
    if not cleaned:
        return None

    if re.search(r"(?:^|[\s`(:=])-\d", cleaned):
        return -1

    # Compound hours + minutes, e.g. "1h 30m" or "1 hour 15 min".
    compound = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\s*(?:and\s+)?(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m)\b",
        cleaned,
        flags=re.IGNORECASE,
    )
    if compound:
        hours = float(compound.group(1))
        mins = float(compound.group(2))
        return int(round(hours * 60 + mins))

    # Hours only, e.g. "1.5h", "2 hours".
    hours_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\b", cleaned, flags=re.IGNORECASE)
    if hours_match:
        return int(round(float(hours_match.group(1)) * 60))

    # Minutes only, e.g. "22 min", "22m", "22 minutes".
    mins_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?|m)\b", cleaned, flags=re.IGNORECASE)
    if mins_match:
        return int(round(float(mins_match.group(1))))

    # Bare number fallback.
    bare_match = re.fullmatch(r"\d+(?:\.\d+)?", cleaned)
    if bare_match:
        return int(round(float(cleaned)))

    return None


def parse_estimated_time(value: Any) -> tuple[int | None, int | None, int | None]:
    """Return (estimated_minutes, build_minutes, test_minutes) from int/float/string."""
    if isinstance(value, bool):
        return None, None, None
    if isinstance(value, int):
        return value, None, None
    if isinstance(value, float):
        return (int(round(value)), None, None) if math.isfinite(value) else (None, None, None)
    if not isinstance(value, str):
        return None, None, None

    text = value.strip()
    if not text:
        return None, None, None

    if re.search(r"(?:^|[\s`(:=])-\d", text):
        return -1, None, None

    build_minutes: int | None = None
    test_minutes: int | None = None
    total_minutes: int | None = None

    build_match = re.search(
        r"build\s*:\s*([^|\n,;]+)",
        text,
        flags=re.IGNORECASE,
    )
    if build_match:
        build_minutes = _parse_duration_minutes(build_match.group(1))

    test_match = re.search(
        r"(?:review\s*(?:&|and)\s*test|test(?:ing)?)\s*:\s*([^|\n,;]+)",
        text,
        flags=re.IGNORECASE,
    )
    if test_match:
        test_minutes = _parse_duration_minutes(test_match.group(1))

    total_match = re.search(
        r"total\s*:\s*([^|\n,;]+)",
        text,
        flags=re.IGNORECASE,
    )
    if total_match:
        total_minutes = _parse_duration_minutes(total_match.group(1))

    if total_minutes is None:
        if build_minutes is not None and test_minutes is not None and build_minutes > 0 and test_minutes > 0:
            total_minutes = build_minutes + test_minutes
        else:
            total_minutes = _parse_duration_minutes(text)

    return total_minutes, build_minutes, test_minutes


def _clean_section_text(lines: list[str]) -> str:
    # Trim leading/trailing blank lines and trailing horizontal rules.
    trimmed = list(lines)
    while trimmed and not trimmed[0].strip():
        trimmed.pop(0)
    while trimmed and (not trimmed[-1].strip() or re.fullmatch(r"[-*_]{3,}", trimmed[-1].strip())):
        trimmed.pop()
    return "\n".join(trimmed).strip()


def _classify_subsection(heading: str) -> str | None:
    norm = re.sub(r"\s+", " ", heading.strip().lower())
    if "token" in norm and "budget" in norm:
        return "token_budget"
    if "estimated" in norm and "time" in norm:
        return "estimated_time"
    if norm in {"time estimate", "duration"}:
        return "estimated_time"
    if "build plan" in norm:
        return "exact_build_plan"
    if (
        ("test" in norm and ("criteria" in norm or "pass/fail" in norm or "post-milestone" in norm or "post milestone" in norm))
        or norm in {"tests", "post-milestone tests", "tests & criteria", "tests and criteria"}
    ):
        return "tests_and_criteria"
    return None


def parse_markdown_playbook(text: str) -> dict[str, Any]:
    """Parse SWF Playbook Markdown into raw milestone dicts."""
    lines = text.splitlines()
    milestone_header_re = re.compile(r"^##\s+Milestone\s+(\d+)\s*(?:[:\-–—]\s*(.*))?$", re.IGNORECASE)
    any_h2_re = re.compile(r"^##\s+")
    h3_re = re.compile(r"^###+\s+(.+?)\s*$")

    blocks: list[tuple[int, str, list[str]]] = []
    current_id: int | None = None
    current_title = ""
    current_lines: list[str] = []

    for line in lines:
        m_header = milestone_header_re.match(line)
        if m_header:
            if current_id is not None:
                blocks.append((current_id, current_title, current_lines))
            current_id = int(m_header.group(1))
            current_title = (m_header.group(2) or "").strip()
            current_lines = []
            continue
        if any_h2_re.match(line):
            if current_id is not None:
                blocks.append((current_id, current_title, current_lines))
                current_id = None
                current_title = ""
                current_lines = []
            continue
        if current_id is not None:
            current_lines.append(line)

    if current_id is not None:
        blocks.append((current_id, current_title, current_lines))

    milestones: list[dict[str, Any]] = []
    for m_id, title, body_lines in blocks:
        sections: dict[str, list[str]] = {}
        active_key: str | None = None
        for line in body_lines:
            h3_match = h3_re.match(line)
            if h3_match:
                active_key = _classify_subsection(h3_match.group(1))
                if active_key is not None and active_key not in sections:
                    sections[active_key] = []
                continue
            if active_key is not None:
                sections[active_key].append(line)

        token_text = _clean_section_text(sections.get("token_budget", []))
        time_text = _clean_section_text(sections.get("estimated_time", []))
        plan_text = _clean_section_text(sections.get("exact_build_plan", []))
        tests_text = _clean_section_text(sections.get("tests_and_criteria", []))

        est_mins, build_mins, test_mins = parse_estimated_time(time_text)
        token_budget = parse_token_budget(token_text)

        milestones.append(
            {
                "id": m_id,
                "title": title,
                "estimated_minutes": est_mins,
                "build_minutes": build_mins,
                "test_minutes": test_mins,
                "token_budget": token_budget,
                "exact_build_plan": plan_text,
                "tests_and_criteria": tests_text,
            }
        )

    return {"format": "markdown", "milestones": milestones}


def _coerce_text_field(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = [str(item).strip() for item in value if str(item).strip()]
        return "\n".join(parts)
    return ""


def parse_json_playbook(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise SwfError(f"Invalid JSON playbook: {exc}", exit_code=1) from exc
    if not isinstance(data, dict) or not isinstance(data.get("milestones"), list):
        raise SwfError("JSON playbook must be an object containing a 'milestones' list.", exit_code=1)

    milestones: list[dict[str, Any]] = []
    for idx, raw in enumerate(data["milestones"], start=1):
        if not isinstance(raw, dict):
            milestones.append(
                {
                    "id": idx,
                    "title": "",
                    "estimated_minutes": None,
                    "build_minutes": None,
                    "test_minutes": None,
                    "token_budget": None,
                    "exact_build_plan": "",
                    "tests_and_criteria": "",
                }
            )
            continue

        m_id = raw.get("id", idx)
        if not isinstance(m_id, int) or isinstance(m_id, bool):
            m_id = idx

        time_source = raw.get("estimated_minutes")
        if time_source is None:
            time_source = raw.get("estimated_time")
        est_mins, parsed_build, parsed_test = parse_estimated_time(time_source)

        build_mins = raw.get("build_minutes")
        if build_mins is None:
            build_mins = parsed_build
        elif isinstance(build_mins, str):
            build_mins = _parse_duration_minutes(build_mins)
        elif isinstance(build_mins, int) and not isinstance(build_mins, bool):
            build_mins = build_mins
        elif isinstance(build_mins, float) and math.isfinite(build_mins):
            build_mins = int(round(build_mins))
        else:
            build_mins = None

        test_mins = raw.get("test_minutes")
        if test_mins is None:
            test_mins = parsed_test
        elif isinstance(test_mins, str):
            test_mins = _parse_duration_minutes(test_mins)
        elif isinstance(test_mins, int) and not isinstance(test_mins, bool):
            test_mins = test_mins
        elif isinstance(test_mins, float) and math.isfinite(test_mins):
            test_mins = int(round(test_mins))
        else:
            test_mins = None

        if est_mins is None and build_mins is not None and test_mins is not None and build_mins > 0 and test_mins > 0:
            est_mins = build_mins + test_mins

        token_budget = parse_token_budget(raw.get("token_budget"))
        plan_text = _coerce_text_field(raw.get("exact_build_plan"))
        tests_text = _coerce_text_field(
            raw.get("tests_and_criteria")
            if raw.get("tests_and_criteria") is not None
            else raw.get("post_milestone_tests")
        )

        milestones.append(
            {
                "id": m_id,
                "title": str(raw.get("title") or "").strip(),
                "estimated_minutes": est_mins,
                "build_minutes": build_mins,
                "test_minutes": test_mins,
                "token_budget": token_budget,
                "exact_build_plan": plan_text,
                "tests_and_criteria": tests_text,
            }
        )

    result: dict[str, Any] = {"format": "json", "milestones": milestones}
    if isinstance(data.get("target_minutes"), int) and not isinstance(data.get("target_minutes"), bool):
        result["target_minutes"] = data["target_minutes"]
    return result


def parse_playbook_file(playbook_path: Path) -> tuple[str, dict[str, Any]]:
    if not playbook_path.is_file():
        raise SwfError(f"Playbook file not found: {playbook_path}", exit_code=1)
    try:
        content = playbook_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise SwfError(f"Playbook file is not valid UTF-8 ({playbook_path}): {exc}", exit_code=1) from exc
    except OSError as exc:
        raise SwfError(f"Failed to read playbook file {playbook_path}: {exc}", exit_code=1) from exc
    stripped = content.lstrip()
    if playbook_path.suffix.lower() == ".json" or stripped.startswith("{"):
        return content, parse_json_playbook(content)
    return content, parse_markdown_playbook(content)


def validate_parsed_playbook(
    parsed: dict[str, Any],
    *,
    target_minutes: int | None,
    allow_large: bool,
) -> dict[str, Any]:
    errors: list[str] = []
    milestones = parsed.get("milestones", [])
    count = len(milestones)

    min_count = LARGE_MIN_MILESTONES if allow_large else DEFAULT_MIN_MILESTONES
    max_count = LARGE_MAX_MILESTONES if allow_large else DEFAULT_MAX_MILESTONES

    if count == 0:
        errors.append("Playbook must define at least 1 milestone (found 0).")
    elif count < min_count or count > max_count:
        mode_note = "with --allow-large" if allow_large else "without --allow-large"
        errors.append(
            f"Milestone count {count} is out of allowed range [{min_count}..{max_count}] ({mode_note})."
        )

    normalized: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    total_minutes = 0

    for idx, m in enumerate(milestones, start=1):
        m_id = m.get("id", idx)
        label = f"Milestone {m_id}"
        if m_id in seen_ids:
            errors.append(f"Duplicate milestone id: {m_id}.")
        seen_ids.add(m_id)

        title = str(m.get("title") or "").strip()
        if not title:
            errors.append(f"{label}: missing non-empty title.")

        plan = str(m.get("exact_build_plan") or "").strip()
        if len(plan) < MIN_SECTION_CHARS:
            errors.append(
                f"{label}: Exact Build Plan must be at least {MIN_SECTION_CHARS} characters (got {len(plan)})."
            )

        tests = str(m.get("tests_and_criteria") or "").strip()
        if len(tests) < MIN_SECTION_CHARS:
            errors.append(
                f"{label}: Tests & Pass/Fail Criteria must be at least {MIN_SECTION_CHARS} characters (got {len(tests)})."
            )

        est_minutes = m.get("estimated_minutes")
        if not isinstance(est_minutes, int) or est_minutes <= 0:
            errors.append(f"{label}: Estimated Time must be a positive number of minutes (got {est_minutes!r}).")
        else:
            total_minutes += est_minutes

        token_budget = m.get("token_budget")
        if not isinstance(token_budget, int) or token_budget <= 0:
            errors.append(f"{label}: Token Budget must be a positive integer (got {token_budget!r}).")
        elif token_budget > MAX_TOKEN_BUDGET:
            errors.append(
                f"{label}: Token Budget {token_budget} exceeds maximum allowed ceiling of {MAX_TOKEN_BUDGET}."
            )

        normalized.append(
            {
                "id": m_id,
                "title": title,
                "estimated_minutes": est_minutes if isinstance(est_minutes, int) else 0,
                "build_minutes": m.get("build_minutes"),
                "test_minutes": m.get("test_minutes"),
                "token_budget": token_budget if isinstance(token_budget, int) else 0,
                "exact_build_plan": plan,
                "tests_and_criteria": tests,
            }
        )

    if target_minutes is not None:
        if target_minutes <= 0:
            errors.append(f"target_minutes must be positive (got {target_minutes}).")
        elif total_minutes > target_minutes:
            errors.append(
                f"Estimated total time ({total_minutes} min) exceeds target_minutes ({target_minutes} min)."
            )

    return {
        "valid": len(errors) == 0,
        "format": parsed.get("format", "unknown"),
        "milestone_count": count,
        "estimated_total_minutes": total_minutes,
        "target_minutes": target_minutes,
        "errors": errors,
        "milestones": normalized,
    }


def render_playbook_markdown(milestones: list[dict[str, Any]]) -> str:
    lines = ["# SWF Normalized Playbook", ""]
    for m in milestones:
        lines.append(f"## Milestone {m['id']}: {m['title']}")
        lines.append("")
        lines.append("### Token Budget")
        lines.append(f"- `{m['token_budget']:,}` tokens")
        lines.append("")
        lines.append("### Estimated Time")
        if m.get("build_minutes") is not None and m.get("test_minutes") is not None:
            lines.append(
                f"- `Build: {m['build_minutes']}m | Review & Test: {m['test_minutes']}m | Total: {m['estimated_minutes']}m`"
            )
        else:
            lines.append(f"- `{m['estimated_minutes']}m`")
        lines.append("")
        lines.append("### Exact Build Plan")
        lines.append(m["exact_build_plan"])
        lines.append("")
        lines.append("### Tests & Pass/Fail Criteria")
        lines.append(m["tests_and_criteria"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def get_milestone(state: dict[str, Any], milestone_id: int) -> dict[str, Any]:
    for m in state.get("milestones", []):
        if m.get("id") == milestone_id:
            return m
    raise SwfError(f"Milestone {milestone_id} not found in run '{state.get('run_id')}'.", exit_code=1)


def get_active_milestone(state: dict[str, Any]) -> dict[str, Any] | None:
    milestones = state.get("milestones", [])
    current_id = state.get("current_milestone")
    if current_id is not None:
        for m in milestones:
            if m.get("id") == current_id:
                if m.get("phase") != "done":
                    return m
                break
    for m in milestones:
        if m.get("phase") != "done":
            return m
    return None


def ensure_mutable_state(state: dict[str, Any]) -> None:
    status = state.get("status")
    if status == "halted":
        reason = state.get("halt_reason") or "Run is halted."
        raise SwfError(f"Run is halted: {reason}", exit_code=2, details={"halt_reason": reason})
    if status == "merged":
        raise SwfError("Run is already merged and immutable.", exit_code=2, details={"status": "merged"})


def compute_next_action(repo_root: Path, run_id: str, state: dict[str, Any]) -> tuple[dict[str, Any], int]:
    run_dir = run_dir_for(repo_root, run_id)
    pr = state.get("pr", {})

    if state.get("status") == "halted":
        m = get_active_milestone(state)
        return (
            {
                "action": "halt_escalate",
                "agent": None,
                "milestone": m.get("id") if m else state.get("current_milestone"),
                "milestone_title": m.get("title") if m else None,
                "phase": "halted",
                "requires_review_after_fix": bool(m.get("requires_review_after_fix", False)) if m else False,
                "fix_attempts": int(m.get("fix_attempts", 0)) if m else 0,
                "fix_size": m.get("fix_size") if m else None,
                "reuse_executor_agent_id": None,
                "artifact_dir": str(run_dir),
                "instructions": f"Run halted: {state.get('halt_reason') or 'manual intervention required'}. Escalate to operator.",
            },
            2,
        )

    if not state.get("playbook_valid") or state.get("status") == "planning":
        return (
            {
                "action": "plan",
                "agent": "swf-planner",
                "milestone": None,
                "milestone_title": None,
                "phase": "planning",
                "requires_review_after_fix": False,
                "fix_attempts": 0,
                "fix_size": None,
                "reuse_executor_agent_id": None,
                "artifact_dir": str(run_dir),
                "instructions": (
                    f"Dispatch fresh swf-planner to create Playbook for '{state.get('issue_ref')}' "
                    f"and run `swf_ctl.py validate-playbook`."
                ),
            },
            0,
        )

    milestones = state.get("milestones", [])
    for m in milestones:
        if m.get("phase") == "halted":
            return (
                {
                    "action": "halt_escalate",
                    "agent": None,
                    "milestone": m.get("id"),
                    "milestone_title": m.get("title"),
                    "phase": "halted",
                    "requires_review_after_fix": bool(m.get("requires_review_after_fix", False)),
                    "fix_attempts": int(m.get("fix_attempts", 0)),
                    "fix_size": m.get("fix_size"),
                    "reuse_executor_agent_id": None,
                    "artifact_dir": str(run_dir / "milestones" / f"m{m['id']}"),
                    "instructions": f"Milestone {m['id']} is halted. Escalate to operator.",
                },
                2,
            )

    active = get_active_milestone(state)
    if active is not None:
        m_id = active["id"]
        phase = active.get("phase")
        artifact_dir = str(run_dir / "milestones" / f"m{m_id}")
        fix_attempts = int(active.get("fix_attempts", 0))
        fix_size = active.get("fix_size")
        executor_agent_id = active.get("executor_agent_id")
        effective_fix_size = fix_size if fix_size is not None else "small"
        can_reuse = (
            (phase == "fix_build" or (phase == "build" and fix_attempts > 0))
            and effective_fix_size == "small"
            and isinstance(executor_agent_id, str)
            and bool(executor_agent_id.strip())
        )
        reuse_executor_agent_id = executor_agent_id.strip() if can_reuse else None

        mapping = {
            "build": (
                "build",
                "swf-executor",
                (
                    f"Reuse warm swf-executor ({reuse_executor_agent_id}) for small review fix on Milestone {m_id} ({active['title']}); record with `record-build`."
                    if reuse_executor_agent_id
                    else f"Dispatch fresh swf-executor for Milestone {m_id} ({active['title']}); record with `record-build`."
                ),
            ),
            "review": (
                "review",
                "swf-reviewer",
                f"Dispatch fresh swf-reviewer for Milestone {m_id} ({active['title']}); record with `record-review`.",
            ),
            "test": (
                "test",
                "swf-tester",
                f"Dispatch fresh swf-tester for Milestone {m_id} ({active['title']}); record with `record-test`.",
            ),
            "replan": (
                "replan",
                "swf-planner",
                f"Dispatch fresh swf-planner to inspect test failure logs for Milestone {m_id}, write remediation plan, and run `record-replan`.",
            ),
            "fix_build": (
                "fix_build",
                "swf-executor",
                (
                    f"Reuse warm swf-executor ({reuse_executor_agent_id}) to execute small remediation fix for Milestone {m_id}; record with `record-build`."
                    if reuse_executor_agent_id
                    else f"Dispatch fresh swf-executor to execute remediation fix for Milestone {m_id}; record with `record-build`."
                ),
            ),
        }
        if phase not in mapping:
            raise SwfError(f"Unexpected milestone phase '{phase}' for Milestone {m_id}.", exit_code=1)
        action, agent, instructions = mapping[phase]
        return (
            {
                "action": action,
                "agent": agent,
                "milestone": m_id,
                "milestone_title": active.get("title"),
                "phase": phase,
                "requires_review_after_fix": bool(active.get("requires_review_after_fix", False)),
                "fix_attempts": fix_attempts,
                "fix_size": fix_size,
                "reuse_executor_agent_id": reuse_executor_agent_id,
                "artifact_dir": artifact_dir,
                "instructions": instructions,
            },
            0,
        )

    # All milestones are done.
    if not pr.get("merged"):
        return (
            {
                "action": "pr_push_review_merge",
                "agent": "swf-release",
                "milestone": None,
                "milestone_title": None,
                "phase": "pr",
                "requires_review_after_fix": False,
                "fix_attempts": 0,
                "fix_size": None,
                "reuse_executor_agent_id": None,
                "artifact_dir": str(run_dir / "pr"),
                "instructions": (
                    f"All milestones complete. Dispatch fresh swf-release on branch '{state.get('branch')}' "
                    "to push, open PR, complete review & CI checks, and merge."
                ),
            },
            0,
        )

    return (
        {
            "action": "complete",
            "agent": None,
            "milestone": None,
            "milestone_title": None,
            "phase": "done",
            "requires_review_after_fix": False,
            "fix_attempts": 0,
            "fix_size": None,
            "reuse_executor_agent_id": None,
            "artifact_dir": str(run_dir),
            "instructions": "All milestones completed and PR merged. SWF run is complete.",
        },
        0,
    )


def _is_git_repo(repo_root: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def cmd_init(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if not args.issue or not args.issue.strip():
        raise SwfError("--issue must be non-empty.", exit_code=1)
    if args.target_minutes is not None and args.target_minutes <= 0:
        raise SwfError("--target-minutes must be a positive integer.", exit_code=1)
    if args.max_fix_attempts <= 0:
        raise SwfError("--max-fix-attempts must be a positive integer.", exit_code=1)

    repo_root = resolve_repo_root(args.repo, active_lookup=False)
    if not repo_root.exists():
        raise SwfError(f"Repository path does not exist: {repo_root}", exit_code=1)

    slug = slugify_issue(args.issue)
    if args.branch is not None:
        branch = validate_branch_name(args.branch)
    else:
        branch = validate_branch_name(f"swf/{slug}")

    if args.create_branch and _is_git_repo(repo_root):
        ref_check = subprocess.run(
            ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if ref_check.returncode == 0:
            checkout_cmd = ["git", "-C", str(repo_root), "checkout", branch]
        else:
            checkout_cmd = ["git", "-C", str(repo_root), "checkout", "-b", branch]
        proc = subprocess.run(
            checkout_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise SwfError(
                f"Failed to create/checkout git branch '{branch}': {proc.stderr.strip() or proc.stdout.strip()}",
                exit_code=1,
            )

    with state_lock(repo_root):
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        base_run_id = validate_run_id(f"{timestamp}-{slug}")
        run_id = base_run_id
        suffix = 2
        while run_dir_for(repo_root, run_id).exists():
            run_id = validate_run_id(f"{base_run_id}-{suffix}")
            suffix += 1

        run_dir = run_dir_for(repo_root, run_id)
        (run_dir / "milestones").mkdir(parents=True, exist_ok=True)
        (run_dir / "pr").mkdir(parents=True, exist_ok=True)

        now = utc_now()
        state: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "run_id": run_id,
            "created_at": now,
            "updated_at": now,
            "repo_root": str(repo_root),
            "issue_ref": args.issue.strip(),
            "branch": branch,
            "target_minutes": args.target_minutes,
            "max_fix_attempts": args.max_fix_attempts,
            "playbook_path": None,
            "playbook_valid": False,
            "estimated_total_minutes": 0,
            "status": "planning",
            "halt_reason": None,
            "current_milestone": None,
            "milestones": [],
            "pr": {
                "number": None,
                "url": None,
                "branch": branch,
                "head_sha": None,
                "approved_sha": None,
                "review_evidence_file": None,
                "review_rounds": 0,
                "copilot_review_requested": False,
                "copilot_approved": False,
                "unresolved_threads": 0,
                "ci_passed": False,
                "merged": False,
            },
            "history": [
                {
                    "timestamp": now,
                    "event": "init",
                    "details": {
                        "issue_ref": args.issue.strip(),
                        "branch": branch,
                        "target_minutes": args.target_minutes,
                        "max_fix_attempts": args.max_fix_attempts,
                        "create_branch": bool(args.create_branch),
                    },
                }
            ],
        }

        atomic_write_json(state_path_for(repo_root, run_id), state)
        atomic_write_text(repo_root / ".swf" / "current_run", f"{run_id}\n")

        bundle_root = get_swf_bundle_root()
        if repo_root.resolve() != bundle_root.resolve():
            atomic_write_json(
                bundle_root / ".swf" / "current_target.json",
                {"repo_root": str(repo_root.resolve()), "run_id": run_id, "active": True},
            )

    return (
        {
            "ok": True,
            "run_id": run_id,
            "repo_root": str(repo_root),
            "branch": branch,
            "status": state["status"],
            "state_path": str(state_path_for(repo_root, run_id)),
        },
        0,
    )


def cmd_validate_playbook(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    playbook_path = Path(args.playbook).expanduser().resolve()
    raw_text, parsed = parse_playbook_file(playbook_path)

    if args.standalone:
        effective_target = args.target_minutes if args.target_minutes is not None else parsed.get("target_minutes")
        report = validate_parsed_playbook(
            parsed,
            target_minutes=effective_target,
            allow_large=bool(args.allow_large),
        )
        report["standalone"] = True
        report["playbook_path"] = str(playbook_path)
        return report, (0 if report["valid"] else 1)

    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    with state_lock(repo_root):
        run_id, state = load_state(repo_root, args.run_id)
        status = state.get("status")
        if status in ("merged", "halted"):
            reason = state.get("halt_reason") if status == "halted" else "run is already merged"
            raise SwfError(
                f"Refusing to validate playbook for run '{run_id}' in terminal status '{status}'"
                + (f": {reason}" if reason else "")
                + ".",
                exit_code=2,
            )

        is_replan = False
        active_milestone: dict[str, Any] | None = None
        if status != "planning":
            active_milestone = get_active_milestone(state)
            if active_milestone is None or active_milestone.get("phase") != "replan":
                active_phase = active_milestone.get("phase") if active_milestone else None
                raise SwfError(
                    f"Refusing to re-validate playbook while run status is '{status}' "
                    f"(active milestone phase='{active_phase}'). Playbook updates are only allowed "
                    "during 'planning' or when the active milestone is in 'replan' phase.",
                    exit_code=2,
                )
            is_replan = True

        effective_target = args.target_minutes
        if effective_target is None:
            effective_target = state.get("target_minutes")
        if effective_target is None:
            effective_target = parsed.get("target_minutes")

        report = validate_parsed_playbook(
            parsed,
            target_minutes=effective_target,
            allow_large=bool(args.allow_large),
        )
        report["standalone"] = False
        report["run_id"] = run_id

        if not report["valid"]:
            return report, 1

        run_dir = run_dir_for(repo_root, run_id)
        target_md = run_dir / "PLAYBOOK.md"
        target_json = run_dir / "playbook.json"

        state_milestones: list[dict[str, Any]] = []
        if is_replan:
            assert active_milestone is not None
            active_id = active_milestone["id"]
            existing_by_id = {m["id"]: m for m in state.get("milestones", [])}
            new_ids = {m["id"] for m in report["milestones"]}

            missing_done = [
                m["id"]
                for m in state.get("milestones", [])
                if m.get("phase") == "done" and m["id"] not in new_ids
            ]
            if missing_done:
                raise SwfError(
                    f"Refusing replan playbook update: cannot delete already completed ('done') milestone(s): {missing_done}.",
                    exit_code=2,
                )

            if active_id not in new_ids:
                raise SwfError(
                    f"Refusing replan playbook update: cannot delete active current_milestone {active_id}.",
                    exit_code=2,
                )

            active_idx = next(idx for idx, m in enumerate(report["milestones"]) if m["id"] == active_id)
            early_new = [
                m["id"]
                for idx, m in enumerate(report["milestones"])
                if m["id"] not in existing_by_id and idx < active_idx
            ]
            if early_new:
                raise SwfError(
                    f"Refusing replan playbook update: newly added milestone(s) {early_new} must be appended after current_milestone {active_id}.",
                    exit_code=2,
                )

            for m in report["milestones"]:
                (run_dir / "milestones" / f"m{m['id']}").mkdir(parents=True, exist_ok=True)
                if m["id"] in existing_by_id:
                    old = existing_by_id[m["id"]]
                    old_artifacts = old.get("artifacts") if isinstance(old.get("artifacts"), dict) else {}
                    state_milestones.append(
                        {
                            "id": m["id"],
                            "title": m["title"],
                            "estimated_minutes": m["estimated_minutes"],
                            "build_minutes": m["build_minutes"],
                            "test_minutes": m["test_minutes"],
                            "token_budget": m["token_budget"],
                            "exact_build_plan": m["exact_build_plan"],
                            "tests_and_criteria": m["tests_and_criteria"],
                            "phase": old.get("phase", "pending"),
                            "fix_attempts": int(old.get("fix_attempts", 0)),
                            "requires_review_after_fix": bool(old.get("requires_review_after_fix", False)),
                            "fix_size": old.get("fix_size"),
                            "executor_agent_id": old.get("executor_agent_id"),
                            "remediation_plans": list(old.get("remediation_plans", [])),
                            "artifacts": {
                                "build_summary": old_artifacts.get("build_summary"),
                                "review_report": old_artifacts.get("review_report"),
                                "test_report": old_artifacts.get("test_report"),
                            },
                        }
                    )
                else:
                    state_milestones.append(
                        {
                            "id": m["id"],
                            "title": m["title"],
                            "estimated_minutes": m["estimated_minutes"],
                            "build_minutes": m["build_minutes"],
                            "test_minutes": m["test_minutes"],
                            "token_budget": m["token_budget"],
                            "exact_build_plan": m["exact_build_plan"],
                            "tests_and_criteria": m["tests_and_criteria"],
                            "phase": "pending",
                            "fix_attempts": 0,
                            "requires_review_after_fix": False,
                            "fix_size": None,
                            "executor_agent_id": None,
                            "remediation_plans": [],
                            "artifacts": {
                                "build_summary": None,
                                "review_report": None,
                                "test_report": None,
                            },
                        }
                    )
            state["current_milestone"] = active_id
        else:
            for idx, m in enumerate(report["milestones"]):
                (run_dir / "milestones" / f"m{m['id']}").mkdir(parents=True, exist_ok=True)
                state_milestones.append(
                    {
                        "id": m["id"],
                        "title": m["title"],
                        "estimated_minutes": m["estimated_minutes"],
                        "build_minutes": m["build_minutes"],
                        "test_minutes": m["test_minutes"],
                        "token_budget": m["token_budget"],
                        "exact_build_plan": m["exact_build_plan"],
                        "tests_and_criteria": m["tests_and_criteria"],
                        "phase": "build" if idx == 0 else "pending",
                        "fix_attempts": 0,
                        "requires_review_after_fix": False,
                        "fix_size": None,
                        "executor_agent_id": None,
                        "remediation_plans": [],
                        "artifacts": {
                            "build_summary": None,
                            "review_report": None,
                            "test_report": None,
                        },
                    }
                )
            state["current_milestone"] = state_milestones[0]["id"]

        if parsed.get("format") == "markdown":
            atomic_write_text(target_md, raw_text if raw_text.endswith("\n") else raw_text + "\n")
        else:
            atomic_write_text(target_md, render_playbook_markdown(report["milestones"]))

        atomic_write_json(
            target_json,
            {
                "schema_version": SCHEMA_VERSION,
                "run_id": run_id,
                "source_playbook": str(playbook_path),
                "estimated_total_minutes": report["estimated_total_minutes"],
                "target_minutes": effective_target,
                "milestones": report["milestones"],
            },
        )

        state["playbook_path"] = str(target_md)
        state["playbook_valid"] = True
        state["estimated_total_minutes"] = report["estimated_total_minutes"]
        if args.target_minutes is not None:
            state["target_minutes"] = args.target_minutes
        state["milestones"] = state_milestones
        state["status"] = "in_progress"
        state["halt_reason"] = None
        append_history(
            state,
            "validate_playbook",
            {
                "source": str(playbook_path),
                "milestone_count": len(state_milestones),
                "estimated_total_minutes": report["estimated_total_minutes"],
                "replan_update": is_replan,
            },
        )
        save_state(repo_root, run_id, state)

    report["playbook_path"] = str(target_md)
    report["playbook_json"] = str(target_json)
    report["status"] = state["status"]
    report["current_milestone"] = state["current_milestone"]
    report["replan_update"] = is_replan
    return report, 0


def cmd_next_action(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    run_id, state = load_state(repo_root, args.run_id)
    return compute_next_action(repo_root, run_id, state)


def _require_current_milestone(state: dict[str, Any], milestone_id: int) -> dict[str, Any]:
    ensure_mutable_state(state)
    if not state.get("playbook_valid"):
        raise SwfError("Playbook has not been validated yet. Run `validate-playbook` first.", exit_code=1)
    m = get_milestone(state, milestone_id)
    if state.get("current_milestone") != milestone_id:
        raise SwfError(
            f"Milestone {milestone_id} is not the active milestone (current_milestone={state.get('current_milestone')}).",
            exit_code=1,
        )
    return m


def cmd_record_build(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    summary_path = validate_optional_file(args.summary_file, "--summary-file")
    executor_agent_id: str | None = None
    if args.executor_agent_id is not None:
        executor_agent_id = args.executor_agent_id.strip()
        if not executor_agent_id:
            raise SwfError("--executor-agent-id must be non-empty.", exit_code=1)

    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    with state_lock(repo_root):
        run_id, state = load_state(repo_root, args.run_id)
        m = _require_current_milestone(state, args.milestone)

        prev_phase = m.get("phase")
        if prev_phase not in ("build", "fix_build"):
            raise SwfError(
                f"record-build is only valid when Milestone {args.milestone} phase is 'build' or 'fix_build' (current: '{prev_phase}').",
                exit_code=1,
            )

        if prev_phase == "build":
            next_phase = "review"
        else:
            next_phase = "review" if m.get("requires_review_after_fix") else "test"

        m["phase"] = next_phase
        if summary_path is not None:
            m["artifacts"]["build_summary"] = summary_path
        if executor_agent_id is not None:
            m["executor_agent_id"] = executor_agent_id

        append_history(
            state,
            "record_build",
            {
                "milestone": args.milestone,
                "from_phase": prev_phase,
                "to_phase": next_phase,
                "summary_file": summary_path,
                "executor_agent_id": m.get("executor_agent_id"),
                "notes": args.notes,
            },
        )
        save_state(repo_root, run_id, state)

    return (
        {
            "ok": True,
            "run_id": run_id,
            "milestone": args.milestone,
            "from_phase": prev_phase,
            "phase": next_phase,
            "requires_review_after_fix": bool(m.get("requires_review_after_fix", False)),
            "executor_agent_id": m.get("executor_agent_id"),
        },
        0,
    )


def cmd_record_review(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    report_path = validate_optional_file(args.report_file, "--report-file")
    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    with state_lock(repo_root):
        run_id, state = load_state(repo_root, args.run_id)
        m = _require_current_milestone(state, args.milestone)

        if m.get("phase") != "review":
            raise SwfError(
                f"record-review is only valid when Milestone {args.milestone} phase is 'review' (current: '{m.get('phase')}').",
                exit_code=1,
            )

        verdict = args.verdict.strip().upper()
        if verdict not in {"PASS", "APPROVE", "REJECT"}:
            raise SwfError(f"Invalid review verdict '{args.verdict}'. Expected PASS, APPROVE, or REJECT.", exit_code=1)

        if report_path is not None:
            m["artifacts"]["review_report"] = report_path

        exit_code = 0
        if verdict in {"PASS", "APPROVE"}:
            m["phase"] = "test"
            m["fix_size"] = None
        else:
            m["fix_attempts"] = int(m.get("fix_attempts", 0)) + 1
            m["fix_size"] = args.fix_size
            max_attempts = int(state.get("max_fix_attempts", 3))
            if m["fix_attempts"] > max_attempts:
                m["phase"] = "halted"
                state["status"] = "halted"
                state["halt_reason"] = (
                    f"Milestone {args.milestone} exceeded max_fix_attempts ({max_attempts}) after review REJECT."
                )
                exit_code = 2
            else:
                m["phase"] = "build"

        append_history(
            state,
            "record_review",
            {
                "milestone": args.milestone,
                "verdict": verdict,
                "to_phase": m["phase"],
                "fix_attempts": m["fix_attempts"],
                "fix_size": m.get("fix_size"),
                "report_file": report_path,
                "notes": args.notes,
            },
        )
        save_state(repo_root, run_id, state)

    return (
        {
            "ok": exit_code == 0,
            "run_id": run_id,
            "milestone": args.milestone,
            "verdict": verdict,
            "phase": m["phase"],
            "fix_attempts": m["fix_attempts"],
            "fix_size": m.get("fix_size"),
            "status": state["status"],
            "halt_reason": state["halt_reason"],
        },
        exit_code,
    )


def cmd_record_test(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    report_path = validate_optional_file(args.report_file, "--report-file")
    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    with state_lock(repo_root):
        run_id, state = load_state(repo_root, args.run_id)
        m = _require_current_milestone(state, args.milestone)

        if m.get("phase") != "test":
            raise SwfError(
                f"record-test is only valid when Milestone {args.milestone} phase is 'test' (current: '{m.get('phase')}').",
                exit_code=1,
            )

        verdict = args.verdict.strip().upper()
        if verdict not in {"PASS", "FAIL"}:
            raise SwfError(f"Invalid test verdict '{args.verdict}'. Expected PASS or FAIL.", exit_code=1)

        if report_path is not None:
            m["artifacts"]["test_report"] = report_path

        exit_code = 0
        if verdict == "PASS":
            m["phase"] = "done"
            next_milestone = None
            for candidate in state.get("milestones", []):
                if candidate.get("phase") != "done":
                    next_milestone = candidate
                    break
            if next_milestone is not None:
                next_milestone["phase"] = "build"
                state["current_milestone"] = next_milestone["id"]
            else:
                state["current_milestone"] = None
                state["status"] = "awaiting_pr"
        else:
            m["fix_attempts"] = int(m.get("fix_attempts", 0)) + 1
            max_attempts = int(state.get("max_fix_attempts", 3))
            if m["fix_attempts"] > max_attempts:
                m["phase"] = "halted"
                state["status"] = "halted"
                state["halt_reason"] = (
                    f"Milestone {args.milestone} exceeded max_fix_attempts ({max_attempts}) after test FAIL."
                )
                exit_code = 2
            else:
                m["requires_review_after_fix"] = False
                m["phase"] = "replan"

        append_history(
            state,
            "record_test",
            {
                "milestone": args.milestone,
                "verdict": verdict,
                "to_phase": m["phase"],
                "fix_attempts": m["fix_attempts"],
                "current_milestone": state.get("current_milestone"),
                "status": state.get("status"),
                "report_file": report_path,
                "notes": args.notes,
            },
        )
        save_state(repo_root, run_id, state)

    return (
        {
            "ok": exit_code == 0,
            "run_id": run_id,
            "milestone": args.milestone,
            "verdict": verdict,
            "phase": m["phase"],
            "fix_attempts": m["fix_attempts"],
            "current_milestone": state.get("current_milestone"),
            "status": state["status"],
            "halt_reason": state["halt_reason"],
        },
        exit_code,
    )


def cmd_record_replan(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    plan_path = validate_optional_file(args.plan_file, "--plan-file")
    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    with state_lock(repo_root):
        run_id, state = load_state(repo_root, args.run_id)
        m = _require_current_milestone(state, args.milestone)

        if m.get("phase") != "replan":
            raise SwfError(
                f"record-replan is only valid when Milestone {args.milestone} phase is 'replan' (current: '{m.get('phase')}').",
                exit_code=1,
            )

        requires_review = bool(args.requires_review_after_fix)

        remediation_entry = {
            "attempt": int(m.get("fix_attempts", 0)),
            "timestamp": utc_now(),
            "plan_file": plan_path,
            "requires_review_after_fix": requires_review,
            "fix_size": args.fix_size,
            "notes": args.notes,
        }
        m.setdefault("remediation_plans", []).append(remediation_entry)
        m["requires_review_after_fix"] = requires_review
        m["fix_size"] = args.fix_size
        m["phase"] = "fix_build"

        append_history(
            state,
            "record_replan",
            {
                "milestone": args.milestone,
                "requires_review_after_fix": requires_review,
                "fix_size": args.fix_size,
                "plan_file": plan_path,
                "notes": args.notes,
            },
        )
        save_state(repo_root, run_id, state)

    return (
        {
            "ok": True,
            "run_id": run_id,
            "milestone": args.milestone,
            "phase": m["phase"],
            "requires_review_after_fix": requires_review,
            "fix_size": args.fix_size,
            "remediation_count": len(m["remediation_plans"]),
        },
        0,
    )


def cmd_record_pr(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    review_evidence_path = validate_optional_file(args.review_evidence_file, "--review-evidence-file")
    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    with state_lock(repo_root):
        run_id, state = load_state(repo_root, args.run_id)
        ensure_mutable_state(state)

        if args.unresolved_threads is not None and args.unresolved_threads < 0:
            raise SwfError("--unresolved-threads must be >= 0.", exit_code=1)
        if args.head_sha is not None and not args.head_sha.strip():
            raise SwfError("--head-sha must be non-empty.", exit_code=1)
        if args.approved_sha is not None and not args.approved_sha.strip():
            raise SwfError("--approved-sha must be non-empty.", exit_code=1)

        pr = dict(state.get("pr", {}))
        if args.number is not None:
            pr["number"] = args.number
        if args.url is not None:
            pr["url"] = args.url
        if args.head_sha is not None:
            pr["head_sha"] = args.head_sha.strip()
        if args.approved_sha is not None:
            pr["approved_sha"] = args.approved_sha.strip()
        if review_evidence_path is not None:
            pr["review_evidence_file"] = review_evidence_path
        if args.review_requested:
            pr["copilot_review_requested"] = True
        if args.copilot_approved:
            pr["copilot_approved"] = True
            pr["review_rounds"] = int(pr.get("review_rounds", 0)) + 1
        elif args.copilot_changes_requested:
            pr["copilot_approved"] = False
            pr["review_rounds"] = int(pr.get("review_rounds", 0)) + 1
        if args.unresolved_threads is not None:
            pr["unresolved_threads"] = args.unresolved_threads
        if args.ci_passed:
            pr["ci_passed"] = True
        elif args.ci_failed:
            pr["ci_passed"] = False

        if args.merged:
            unmet: list[str] = []
            milestones = state.get("milestones", [])
            if not state.get("playbook_valid") or not milestones or any(m.get("phase") != "done" for m in milestones):
                unmet.append("all milestones must be in phase 'done'")
            if not pr.get("copilot_approved"):
                unmet.append("pr.copilot_approved must be true")
            if int(pr.get("unresolved_threads", 0)) != 0:
                unmet.append(f"pr.unresolved_threads must be 0 (got {pr.get('unresolved_threads')})")
            if not pr.get("ci_passed"):
                unmet.append("pr.ci_passed must be true")
            head_sha = pr.get("head_sha")
            approved_sha = pr.get("approved_sha")
            if not (isinstance(head_sha, str) and head_sha.strip() and isinstance(approved_sha, str) and approved_sha.strip()):
                unmet.append("both pr.head_sha and pr.approved_sha must be recorded before merge")
            elif head_sha != approved_sha:
                unmet.append(f"approval SHA mismatch (head_sha={head_sha}, approved_sha={approved_sha})")

            if unmet:
                return (
                    {
                        "ok": False,
                        "run_id": run_id,
                        "error": "Merge gate refused: " + "; ".join(unmet),
                        "unmet_gates": unmet,
                        "pr": pr,
                        "status": state["status"],
                    },
                    2,
                )

            pr["merged"] = True
            state["status"] = "merged"

        state["pr"] = pr
        append_history(
            state,
            "record_pr",
            {
                "number": pr.get("number"),
                "head_sha": pr.get("head_sha"),
                "approved_sha": pr.get("approved_sha"),
                "review_evidence_file": pr.get("review_evidence_file"),
                "copilot_approved": pr.get("copilot_approved"),
                "unresolved_threads": pr.get("unresolved_threads"),
                "ci_passed": pr.get("ci_passed"),
                "merged": pr.get("merged"),
            },
        )
        save_state(repo_root, run_id, state)
        if args.merged:
            clear_current_target_if_matches(repo_root, run_id)

    return (
        {
            "ok": True,
            "run_id": run_id,
            "status": state["status"],
            "pr": pr,
        },
        0,
    )


def cmd_status(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    repo_root = resolve_repo_root(args.repo, active_lookup=True)
    run_id, state = load_state(repo_root, args.run_id)
    next_act, _ = compute_next_action(repo_root, run_id, state)

    compact_milestones = [
        {
            "id": m.get("id"),
            "title": str(m.get("title", ""))[:80],
            "phase": m.get("phase"),
            "estimated_minutes": m.get("estimated_minutes"),
            "token_budget": m.get("token_budget"),
            "fix_attempts": m.get("fix_attempts", 0),
            "requires_review_after_fix": bool(m.get("requires_review_after_fix", False)),
        }
        for m in state.get("milestones", [])
    ]

    summary = {
        "schema_version": state.get("schema_version", SCHEMA_VERSION),
        "run_id": run_id,
        "status": state.get("status"),
        "repo_root": state.get("repo_root"),
        "issue_ref": state.get("issue_ref"),
        "branch": state.get("branch"),
        "target_minutes": state.get("target_minutes"),
        "max_fix_attempts": state.get("max_fix_attempts"),
        "playbook_valid": state.get("playbook_valid"),
        "estimated_total_minutes": state.get("estimated_total_minutes"),
        "current_milestone": state.get("current_milestone"),
        "halt_reason": state.get("halt_reason"),
        "next_action": next_act.get("action"),
        "next_agent": next_act.get("agent"),
        "milestones": compact_milestones,
        "pr": state.get("pr"),
        "history_count": len(state.get("history", [])),
    }
    return summary, 0


def format_human(command: str, payload: dict[str, Any]) -> str:
    if command == "status":
        lines = [
            f"Run: {payload['run_id']} ({payload['status']})",
            f"Repo: {payload['repo_root']} | Branch: {payload['branch']} | Issue: {payload['issue_ref']}",
            f"Playbook valid: {payload['playbook_valid']} | Est: {payload['estimated_total_minutes']}m / Target: {payload['target_minutes']}",
            f"Next: {payload['next_action']} (agent={payload['next_agent']})",
        ]
        if payload.get("halt_reason"):
            lines.append(f"Halt reason: {payload['halt_reason']}")
        for m in payload.get("milestones", []):
            lines.append(
                f"  M{m['id']} [{m['phase']}] {m['title']} "
                f"({m['estimated_minutes']}m, {m['token_budget']} tok, fixes={m['fix_attempts']})"
            )
        pr = payload.get("pr") or {}
        lines.append(
            f"PR: #{pr.get('number')} approved={pr.get('copilot_approved')} "
            f"threads={pr.get('unresolved_threads')} ci={pr.get('ci_passed')} merged={pr.get('merged')}"
        )
        return "\n".join(lines)

    if command == "next-action":
        return (
            f"action={payload['action']} agent={payload['agent']} "
            f"milestone={payload['milestone']} phase={payload['phase']} "
            f"fixes={payload['fix_attempts']} fix_size={payload.get('fix_size')} "
            f"reuse_executor_agent_id={payload.get('reuse_executor_agent_id')} "
            f"requires_review_after_fix={payload['requires_review_after_fix']}\n"
            f"artifact_dir={payload['artifact_dir']}\n"
            f"instructions={payload['instructions']}"
        )

    if command == "validate-playbook":
        if payload.get("valid"):
            return (
                f"VALID playbook ({payload['format']}): {payload['milestone_count']} milestones, "
                f"estimated_total={payload['estimated_total_minutes']}m"
                + (f" / target={payload['target_minutes']}m" if payload.get("target_minutes") is not None else "")
            )
        err_lines = "\n".join(f"  - {e}" for e in payload.get("errors", []))
        return f"INVALID playbook ({len(payload.get('errors', []))} errors):\n{err_lines}"

    if "error" in payload:
        return f"ERROR: {payload['error']}"

    return " ".join(f"{k}={v}" for k, v in payload.items() if k != "milestones")


def build_parser() -> argparse.ArgumentParser:
    top_common = argparse.ArgumentParser(add_help=False)
    top_common.add_argument("--repo", default=None, help="Target repository root")
    top_common.add_argument("--run-id", dest="run_id", default=None, help="Explicit SWF run ID")
    top_common.add_argument("--json", dest="as_json", action="store_true", default=False, help="Emit JSON output")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--repo", default=argparse.SUPPRESS, help="Target repository root")
    sub_common.add_argument("--run-id", dest="run_id", default=argparse.SUPPRESS, help="Explicit SWF run ID")
    sub_common.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")

    parser = argparse.ArgumentParser(
        prog="swf_ctl.py",
        description="SWF control plane for playbook validation and lifecycle state transitions.",
        parents=[top_common],
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    p_init = subparsers.add_parser("init", parents=[sub_common], help="Initialize a new SWF run")
    p_init.add_argument("--issue", required=True, help="Issue reference (e.g. #42) or feature prompt")
    p_init.add_argument("--target-minutes", type=int, default=None, help="Target total timeline in minutes")
    p_init.add_argument("--max-fix-attempts", type=int, default=3, help="Max fix/retry attempts per milestone")
    p_init.add_argument("--branch", default=None, help="Feature branch name (default: swf/<slug>)")
    p_init.add_argument("--create-branch", action="store_true", help="Create/checkout branch in target git repo")

    p_val = subparsers.add_parser("validate-playbook", parents=[sub_common], help="Validate and load a Playbook")
    p_val.add_argument("--playbook", required=True, help="Path to Markdown or JSON Playbook file")
    p_val.add_argument("--target-minutes", type=int, default=None, help="Override target total minutes")
    p_val.add_argument("--allow-large", action="store_true", help="Allow 1..20 milestones instead of 2..8")
    p_val.add_argument("--standalone", action="store_true", help="Validate without requiring an active run")

    subparsers.add_parser("next-action", parents=[sub_common], help="Compute next deterministic lifecycle action")

    p_build = subparsers.add_parser("record-build", parents=[sub_common], help="Record milestone build completion")
    p_build.add_argument("--milestone", type=int, required=True, help="Milestone ID")
    p_build.add_argument("--summary-file", default=None, help="Path to build summary artifact")
    p_build.add_argument("--executor-agent-id", dest="executor_agent_id", default=None, help="Executor agent ID for potential warm reuse")
    p_build.add_argument("--notes", default=None, help="Optional build notes")

    p_rev = subparsers.add_parser("record-review", parents=[sub_common], help="Record milestone review verdict")
    p_rev.add_argument("--milestone", type=int, required=True, help="Milestone ID")
    p_rev.add_argument("--verdict", required=True, help="PASS, APPROVE, or REJECT")
    p_rev.add_argument("--report-file", default=None, help="Path to review report artifact")
    p_rev.add_argument(
        "--fix-size",
        dest="fix_size",
        choices=["small", "large"],
        default="small",
        help="Fix scope on REJECT (small enables warm-executor reuse)",
    )
    p_rev.add_argument("--notes", default=None, help="Optional review notes")

    p_test = subparsers.add_parser("record-test", parents=[sub_common], help="Record milestone test verdict")
    p_test.add_argument("--milestone", type=int, required=True, help="Milestone ID")
    p_test.add_argument("--verdict", required=True, help="PASS or FAIL")
    p_test.add_argument("--report-file", default=None, help="Path to test report artifact")
    p_test.add_argument("--notes", default=None, help="Optional test notes")

    p_replan = subparsers.add_parser("record-replan", parents=[sub_common], help="Record failure remediation plan")
    p_replan.add_argument("--milestone", type=int, required=True, help="Milestone ID")
    p_replan.add_argument("--plan-file", default=None, help="Path to remediation plan file")
    p_replan.add_argument(
        "--fix-size",
        dest="fix_size",
        choices=["small", "large"],
        default="small",
        help="Fix scope for remediation (small enables warm-executor reuse)",
    )
    rev_group = p_replan.add_mutually_exclusive_group()
    rev_group.add_argument(
        "--requires-review-after-fix",
        dest="requires_review_after_fix",
        action="store_true",
        default=False,
        help="Require separate review after fix_build",
    )
    rev_group.add_argument(
        "--no-requires-review-after-fix",
        dest="requires_review_after_fix",
        action="store_false",
        help="Skip separate review after fix_build (default)",
    )
    p_replan.add_argument("--notes", default=None, help="Optional remediation notes")

    p_pr = subparsers.add_parser("record-pr", parents=[sub_common], help="Record Stage 4 PR & merge state")
    p_pr.add_argument("--number", type=int, default=None, help="PR number")
    p_pr.add_argument("--url", default=None, help="PR URL")
    p_pr.add_argument("--head-sha", dest="head_sha", default=None, help="Current PR head commit SHA")
    p_pr.add_argument("--approved-sha", dest="approved_sha", default=None, help="Commit SHA approved by remote review")
    p_pr.add_argument(
        "--review-evidence-file",
        dest="review_evidence_file",
        default=None,
        help="Path to PR review evidence artifact",
    )
    p_pr.add_argument("--review-requested", action="store_true", help="Mark remote review as requested")
    pr_rev_group = p_pr.add_mutually_exclusive_group()
    pr_rev_group.add_argument("--copilot-approved", action="store_true", help="Mark remote review approved")
    pr_rev_group.add_argument(
        "--copilot-changes-requested",
        action="store_true",
        help="Mark remote review as requesting changes",
    )
    p_pr.add_argument("--unresolved-threads", type=int, default=None, help="Number of unresolved review threads")
    pr_ci_group = p_pr.add_mutually_exclusive_group()
    pr_ci_group.add_argument("--ci-passed", action="store_true", help="Mark CI checks passed")
    pr_ci_group.add_argument("--ci-failed", action="store_true", help="Mark CI checks failed")
    p_pr.add_argument("--merged", action="store_true", help="Mark PR merged (enforces merge gates)")

    subparsers.add_parser("status", parents=[sub_common], help="Show concise run status")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    handlers = {
        "init": cmd_init,
        "validate-playbook": cmd_validate_playbook,
        "next-action": cmd_next_action,
        "record-build": cmd_record_build,
        "record-review": cmd_record_review,
        "record-test": cmd_record_test,
        "record-replan": cmd_record_replan,
        "record-pr": cmd_record_pr,
        "status": cmd_status,
    }

    try:
        payload, exit_code = handlers[args.command](args)
    except SwfError as exc:
        err_payload = {"ok": False, "error": exc.message, **exc.details}
        if args.as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"ERROR: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        err_payload = {"ok": False, "error": f"I/O error: {exc}"}
        if args.as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"ERROR: I/O error: {exc}", file=sys.stderr)
        return 1
    except (KeyError, ValueError, TypeError) as exc:
        err_payload = {"ok": False, "error": f"Invalid state or input data: {exc}"}
        if args.as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"ERROR: Invalid state or input data: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(format_human(args.command, payload))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
