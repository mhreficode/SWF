#!/usr/bin/env python3
"""SWF deterministic hook runner for preToolUse, postToolUse, and sessionStart.

Standard library only. Enforces workspace boundaries, secret and authorship
hygiene, dangerous command guards, subagent role write confinement, protected
branch checks, and verified PR merge gates.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_STDIN_BYTES = 8 * 1024 * 1024
MAX_WALK_DEPTH = 16
MAX_WALK_NODES = 10_000
MAX_SHELL_RECURSION = 6
MAX_BANNER_CHARS = 780

SHELL_TOOL_RE = re.compile(r"(?:bash|shell|powershell|terminal)", re.IGNORECASE)
WRITE_TOOLS = {"create", "edit", "write", "multiedit", "notebookedit", "apply_patch"}
PATCH_KEYS = {"patch", "input"}
SHELL_STDIN_KEYS = {"input", "text", "chars"}

RESTRICTED_ALLOWED_ENV_EXACT = {
    "CI",
    "TZ",
    "LANG",
    "TERM",
    "NO_COLOR",
    "FORCE_COLOR",
    "NODE_ENV",
    "PYTHONDONTWRITEBYTECODE",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
}
RESTRICTED_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9._:-]{0,64}$")
RESTRICTED_TZ_VALUE_RE = re.compile(r"^[A-Za-z0-9_+]+(?:/[A-Za-z0-9_+-]+){0,2}$")

RESTRICTED_READONLY_UTILS = {
    "ls",
    "pwd",
    "whoami",
    "id",
    "date",
    "uname",
    "wc",
    "head",
    "tail",
    "cat",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "stat",
    "diff",
    "sort",
    "uniq",
    "cut",
    "tr",
    "true",
    "false",
    "echo",
    "printf",
    "which",
}

RESTRICTED_GIT_READONLY_SUBS = {
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "ls-files",
    "branch",
}

RESTRICTED_GH_READONLY_SUBS = {
    ("issue", "view"),
    ("issue", "list"),
    ("pr", "view"),
    ("pr", "list"),
    ("pr", "checks"),
    ("pr", "diff"),
    ("repo", "view"),
    ("status",),
}

RESTRICTED_NPM_RUN_SCRIPTS = {
    "test",
    "test:api",
    "test:web",
    "test:unit",
    "lint",
    "typecheck",
    "check",
    "workshop:validate",
}

RESTRICTED_PYTHON_MODULES = {"pytest", "unittest", "py_compile"}

SHELL_CONTROL_KEYWORDS = {
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "while",
    "until",
    "do",
    "done",
    "case",
    "esac",
    "!",
    "{",
    "}",
    "(",
    ")",
}
SHELL_EXECUTABLES = {"bash", "sh", "zsh", "dash", "ksh", "ash", "csh", "tcsh"}
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")

PATH_KEYS = {
    "path",
    "file_path",
    "notebook_path",
    "paths",
    "file_paths",
    "files",
    "directory",
    "target",
    "target_file",
    "filename",
}
CONTENT_KEYS = {
    "file_text",
    "content",
    "new_str",
    "new_string",
    "new_source",
    "new_text",
}
COMMAND_KEYS = {"command", "cmd"}
FREE_TEXT_KEYS = {
    "pattern",
    "query",
    "prompt",
    "description",
    "message",
    "summary",
    "old_str",
    "old_string",
    "file_text",
    "content",
    "new_str",
    "new_string",
    "new_source",
    "new_text",
    "glob",
    "regex",
    "text",
}

RESTRICTED_ROLES = {"swf-planner", "swf-reviewer", "swf-tester"}
PROTECTED_BRANCHES = {"main", "master"}

ROLE_ALLOWED_CTL_SUBCOMMANDS: dict[str, set[str]] = {
    "swf-planner": {"status", "next-action", "validate-playbook", "record-replan"},
    "swf-reviewer": {"status", "next-action", "record-review"},
    "swf-tester": {"status", "next-action", "record-test"},
}

SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"-----BEGIN (?:(?:RSA|EC|OPENSSH|DSA|PGP) )?(?:PRIVATE )?KEY-----"),
        "private key block",
    ),
    (re.compile(r"\bghp_[A-Za-z0-9]{30,}\b"), "GitHub personal access token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b"), "GitHub fine-grained token"),
    (re.compile(r"\bgho_[A-Za-z0-9]{30,}\b"), "GitHub OAuth token"),
    (re.compile(r"\bgh[usr]_[A-Za-z0-9]{30,}\b"), "GitHub token"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS access key ID"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "API secret key"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "Slack token"),
]

_AUTOMATED_AUTHORS = ("ai", "copilot", "claude", "gpt", "chatgpt", "openai", "anthropic", "bot")
_AUTHOR_ALT = "|".join(_AUTOMATED_AUTHORS)

AUTHORSHIP_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?i)\bco-authored-by:\s*[^\n]*(?:\b(?:" + _AUTHOR_ALT + r")\b|\[bot\])"
        ),
        "automated Co-Authored-By trailer",
    ),
    (
        re.compile(r"(?i)\bgenerated\s+(?:by|with)\s+(?:claude(?:\s+code)?|" + _AUTHOR_ALT + r")\b"),
        "automated authorship phrase",
    ),
]

CMD_BOUNDARY = r"(?:^|[;&|(\n`]|\$\()\s*"

DANGEROUS_COMMAND_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(CMD_BOUNDARY + r"(?:env\s+(?:\w+=\S+\s+)*)?sudo(?:\s|$)"),
        "privilege escalation via sudo",
    ),
    (
        re.compile(CMD_BOUNDARY + r"su\s+(?:-(?:\s|$)|--login(?:\s|$)|root(?:\s|$))"),
        "privilege escalation via su",
    ),
    (
        re.compile(CMD_BOUNDARY + r"git\s+(?:-[^\n;]*?\s+)?reset\s+[^\n;|&]*--hard\b"),
        "destructive git reset --hard",
    ),
    (
        re.compile(
            CMD_BOUNDARY
            + r"git\s+(?:-[^\n;]*?\s+)?clean\s+[^\n;|&]*(?:-[a-zA-Z]*f[a-zA-Z]*d[a-zA-Z]*x|-[a-zA-Z]*f[a-zA-Z]*x[a-zA-Z]*d|-[a-zA-Z]*d[a-zA-Z]*f[a-zA-Z]*x|-[a-zA-Z]*d[a-zA-Z]*x[a-zA-Z]*f|-[a-zA-Z]*x[a-zA-Z]*f[a-zA-Z]*d|-[a-zA-Z]*x[a-zA-Z]*d[a-zA-Z]*f)\b"
        ),
        "destructive git clean -fdx",
    ),
    (
        re.compile(CMD_BOUNDARY + r"(?:apt|apt-get|snap)\s+"),
        "system package manager command",
    ),
    (
        re.compile(
            CMD_BOUNDARY + r"npm\s+(?:(?:install|i)\s+[^\n;|&]*(?:-g\b|--global\b)|(?:-g|--global)\s+(?:install|i)\b)"
        ),
        "global npm install",
    ),
    (
        re.compile(CMD_BOUNDARY + r"(?:pkill|killall)\b"),
        "name-based process termination (pkill/killall)",
    ),
    (
        re.compile(r"\$\{[^}]*@P\}"),
        "shell parameter transformation obfuscation",
    ),
    (
        re.compile(CMD_BOUNDARY + r"eval(?:\s|$)"),
        "dynamic shell evaluation via eval",
    ),
    (
        re.compile(r"(?:^|[\s\"'=<>])/(?:var/)?tmp(?:/|\b)"),
        "/tmp path usage is forbidden",
    ),
    (
        re.compile(r"\$(?:\{TMPDIR\}|TMPDIR\b)"),
        "$TMPDIR usage is forbidden",
    ),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_bundle_root() -> Path:
    env_root = os.environ.get("SWF_BUNDLE_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def _forbidden_roots() -> list[Path]:
    home = Path.home()
    candidates = [
        Path("/tmp"),
        Path("/tmp").resolve(),
        Path("/var/tmp"),
        Path("/var/tmp").resolve(),
        home / ".copilot",
        (home / ".copilot").resolve(),
        home / ".ssh",
        (home / ".ssh").resolve(),
        home / ".aws",
        (home / ".aws").resolve(),
        home / ".gnupg",
        (home / ".gnupg").resolve(),
        Path("/etc"),
        Path("/etc").resolve(),
        Path("/root"),
        Path("/root").resolve(),
    ]
    seen: list[Path] = []
    for p in candidates:
        if p not in seen:
            seen.append(p)
    return seen


def _sensitive_shell_path_rules() -> list[tuple[re.Pattern[str], str]]:
    home_esc = re.escape(str(Path.home().resolve()))
    return [
        (
            re.compile(r"(?:^|[\s\"'=<>])(?:~|\$(?:\{HOME\}|HOME)|" + home_esc + r")/\.ssh(?:/|\b)"),
            "sensitive outside-workspace path ~/.ssh",
        ),
        (
            re.compile(r"(?:^|[\s\"'=<>])(?:~|\$(?:\{HOME\}|HOME)|" + home_esc + r")/\.aws(?:/|\b)"),
            "sensitive outside-workspace path ~/.aws",
        ),
        (
            re.compile(r"(?:^|[\s\"'=<>])(?:~|\$(?:\{HOME\}|HOME)|" + home_esc + r")/\.gnupg(?:/|\b)"),
            "sensitive outside-workspace path ~/.gnupg",
        ),
        (
            re.compile(r"(?:^|[\s\"'=<>])(?:~|\$(?:\{HOME\}|HOME)|" + home_esc + r")/\.copilot(?:/|\b)"),
            "sensitive outside-workspace path ~/.copilot",
        ),
        (
            re.compile(r"(?:^|[\s\"'=<>])/etc/shadow(?:/|\b)"),
            "sensitive system path /etc/shadow",
        ),
        (
            re.compile(r"(?:^|[\s\"'=<>])/root(?:/|\b)"),
            "sensitive system path /root",
        ),
    ]


def _is_under(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def _find_git_top_level(start: Path) -> Path | None:
    cur = start if start.is_dir() else start.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate.resolve()
    return None


def _is_safe_target_root(candidate: Path) -> bool:
    """Validate that an operator-configured target repo path is a safe non-system directory."""
    if not candidate.is_dir():
        return False
    # Never allow filesystem root or the user's entire home directory as a target repo.
    if candidate == candidate.parent or candidate == Path.home().resolve():
        return False
    for forbidden in _forbidden_roots():
        if _is_under(candidate, forbidden) or _is_under(forbidden, candidate):
            return False
    system_prefixes = (
        Path("/usr"),
        Path("/bin"),
        Path("/sbin"),
        Path("/lib"),
        Path("/lib64"),
        Path("/boot"),
        Path("/dev"),
        Path("/proc"),
        Path("/sys"),
        Path("/var"),
        Path("/opt"),
        Path("/srv"),
    )
    for sys_dir in system_prefixes:
        if _is_under(candidate, sys_dir) or _is_under(candidate, sys_dir.resolve()):
            return False
    return True


def get_allowed_roots(event_cwd: Path | None, bundle_root: Path) -> list[Path]:
    env_allowed = os.environ.get("SWF_ALLOWED_ROOT", "").strip()
    if env_allowed:
        return [Path(env_allowed).expanduser().resolve()]

    roots: list[Path] = [bundle_root]

    env_target = os.environ.get("SWF_TARGET_REPO", "").strip()
    if env_target:
        resolved_target = Path(env_target).expanduser().resolve()
        if _is_safe_target_root(resolved_target) and resolved_target not in roots:
            roots.append(resolved_target)

    target_info = _read_current_target(bundle_root)
    if target_info is not None:
        target_repo = Path(target_info["repo_root"]).resolve()
        if _is_under(target_repo, bundle_root) and target_repo not in roots:
            roots.append(target_repo)

    if event_cwd is not None and any(_is_under(event_cwd, r) for r in roots):
        git_top = _find_git_top_level(event_cwd)
        if git_top is not None and any(_is_under(git_top, r) for r in roots) and git_top not in roots:
            roots.append(git_top)

    return roots


def _read_current_target(bundle_root: Path) -> dict[str, Any] | None:
    pointer = bundle_root / ".swf" / "current_target.json"
    if not pointer.is_file():
        return None
    try:
        data = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("active") is False:
        return None
    repo_root = data.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root.strip():
        return None
    resolved = Path(repo_root).expanduser().resolve()
    if not resolved.exists():
        return None
    return {"repo_root": str(resolved), "run_id": data.get("run_id")}


def _emit_json(payload: dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
    return 0


def _allow() -> int:
    return _emit_json({"permissionDecision": "allow"})


def _deny(reason: str) -> int:
    return _emit_json(
        {
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    )


def _read_stdin_bounded() -> tuple[str | None, str | None]:
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        return None, "fail-closed: hook event exceeds size limit"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "fail-closed: hook event is not valid UTF-8"
    return text, None


def _parse_event(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    if not raw_text or not raw_text.strip():
        return None, "fail-closed: invalid hook event (empty stdin)"
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        return None, "fail-closed: invalid hook event (malformed JSON)"
    if not isinstance(payload, dict):
        return None, "fail-closed: invalid hook event (top-level JSON must be an object)"
    return payload, None


def _extract_tool_name(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    has_camel = "toolName" in payload and payload["toolName"] is not None
    has_snake = "tool_name" in payload and payload["tool_name"] is not None
    if has_camel and not isinstance(payload["toolName"], str):
        return None, "fail-closed: Missing or empty toolName"
    if has_snake and not isinstance(payload["tool_name"], str):
        return None, "fail-closed: Missing or empty toolName"
    if has_camel and has_snake and payload["toolName"] != payload["tool_name"]:
        return None, "fail-closed: conflicting toolName and tool_name"
    name = payload["toolName"] if has_camel else (payload["tool_name"] if has_snake else "")
    if not isinstance(name, str) or not name.strip():
        return None, "fail-closed: Missing or empty toolName"
    return name, None


def _decode_single_args(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    if value is None or value == "":
        return {}, None
    if isinstance(value, dict):
        return value, None
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None, "fail-closed: malformed toolArgs JSON string"
        if not isinstance(decoded, dict):
            return None, "fail-closed: non-object toolArgs after JSON decoding"
        return decoded, None
    return None, "fail-closed: non-object toolArgs"


def _extract_tool_args(payload: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    has_camel = "toolArgs" in payload and payload["toolArgs"] is not None
    has_snake = "tool_input" in payload and payload["tool_input"] is not None
    if has_camel and has_snake:
        a, err_a = _decode_single_args(payload["toolArgs"])
        if err_a:
            return None, err_a
        b, err_b = _decode_single_args(payload["tool_input"])
        if err_b:
            return None, err_b
        if a != b:
            return None, "fail-closed: conflicting toolArgs and tool_input"
        return a, None
    if has_camel:
        return _decode_single_args(payload["toolArgs"])
    if has_snake:
        return _decode_single_args(payload["tool_input"])
    return {}, None


def _normalize_role(payload: dict[str, Any]) -> str:
    raw = payload.get("agentType")
    if not isinstance(raw, str) or not raw.strip():
        raw = payload.get("agent_type")
    if not isinstance(raw, str) or not raw.strip():
        raw = os.environ.get("SWF_AGENT_ROLE", "")
    role = raw.strip().lower()
    if ":" in role:
        role = role.rsplit(":", 1)[-1]
    if "/" in role:
        role = role.rsplit("/", 1)[-1]
    role = role.replace("_", "-")
    return role


def _resolve_event_cwd(payload: dict[str, Any]) -> tuple[Path | None, str | None]:
    raw_cwd = payload.get("cwd")
    if raw_cwd is None or raw_cwd == "":
        return None, None
    if not isinstance(raw_cwd, str):
        return None, "fail-closed: cwd must be a string"
    return Path(raw_cwd).expanduser().resolve(strict=False), None


def _collect_args(
    args: dict[str, Any],
    *,
    is_shell_tool: bool = False,
) -> tuple[list[str], list[str], list[str], list[str], str | None]:
    """Collect path, content, command, and patch strings from toolArgs."""
    paths: list[str] = []
    contents: list[str] = []
    commands: list[str] = []
    patches: list[str] = []
    nodes = 0

    def walk(obj: Any, ancestor_kind: str | None, depth: int) -> str | None:
        nonlocal nodes
        if depth > MAX_WALK_DEPTH:
            return "fail-closed: toolArgs nesting depth exceeded"
        nodes += 1
        if nodes > MAX_WALK_NODES:
            return "fail-closed: toolArgs size limit exceeded"

        if isinstance(obj, str):
            if ancestor_kind == "path":
                paths.append(obj)
            elif ancestor_kind == "content":
                contents.append(obj)
            elif ancestor_kind == "command":
                commands.append(obj)
            elif ancestor_kind == "patch":
                patches.append(obj)
            return None

        if isinstance(obj, list):
            for item in obj:
                err = walk(item, ancestor_kind, depth + 1)
                if err:
                    return err
            return None

        if isinstance(obj, dict):
            for key, val in obj.items():
                k = str(key)
                if k in PATH_KEYS:
                    next_kind = "path"
                elif k in COMMAND_KEYS or (is_shell_tool and k in SHELL_STDIN_KEYS):
                    next_kind = "command"
                elif k in PATCH_KEYS:
                    next_kind = "patch"
                elif k in CONTENT_KEYS:
                    next_kind = "content"
                elif k in FREE_TEXT_KEYS:
                    next_kind = None
                elif k == "edits":
                    next_kind = None
                else:
                    next_kind = ancestor_kind
                err = walk(val, next_kind, depth + 1)
                if err:
                    return err
            return None

        return None

    err = walk(args, None, 0)
    return paths, contents, commands, patches, err


def _looks_like_apply_patch(text: str) -> bool:
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if stripped.startswith("*** Begin Patch") or stripped.startswith("*** Add File:") or stripped.startswith("*** Update File:") or stripped.startswith("*** Delete File:"):
            return True
    return False


def _parse_apply_patch(patch_text: str) -> tuple[list[tuple[str, str]], str | None]:
    """Parse apply_patch text into (target_path, added_content) operations. Fail-closed on invalid patches."""
    if not isinstance(patch_text, str) or not patch_text.strip():
        return [], "fail-closed: empty apply_patch payload"

    lines = patch_text.replace("\r\n", "\n").split("\n")
    begin_idx: int | None = None
    end_idx: int | None = None
    for idx, line in enumerate(lines):
        s = line.strip()
        if begin_idx is None and s == "*** Begin Patch":
            begin_idx = idx
            continue
        if begin_idx is not None and s == "*** End Patch":
            end_idx = idx
            break

    if begin_idx is None or end_idx is None or end_idx <= begin_idx:
        return [], "fail-closed: malformed apply_patch (missing '*** Begin Patch' or '*** End Patch')"

    operations: list[tuple[str, str]] = []
    cur_targets: list[str] = []
    cur_added: list[str] = []

    def flush() -> None:
        if cur_targets:
            added_text = "\n".join(cur_added)
            for t in cur_targets:
                operations.append((t, added_text))

    header_re = re.compile(r"^\*\*\*\s+(Add File|Update File|Delete File):\s*(.+)$")
    move_re = re.compile(r"^\*\*\*\s+Move to:\s*(.+)$")

    for raw_line in lines[begin_idx + 1 : end_idx]:
        stripped = raw_line.strip()
        m_hdr = header_re.match(stripped)
        if m_hdr:
            flush()
            cur_targets = []
            cur_added = []
            path_val = m_hdr.group(2).strip()
            if not path_val or any(ord(c) < 32 or ord(c) == 127 for c in path_val):
                return [], "fail-closed: invalid file path in apply_patch header"
            cur_targets.append(path_val)
            continue

        m_move = move_re.match(stripped)
        if m_move:
            if not cur_targets:
                return [], "fail-closed: '*** Move to:' without preceding file header in apply_patch"
            dest_val = m_move.group(1).strip()
            if not dest_val or any(ord(c) < 32 or ord(c) == 127 for c in dest_val):
                return [], "fail-closed: invalid move destination in apply_patch"
            cur_targets.append(dest_val)
            continue

        if stripped == "*** End of File":
            continue

        if cur_targets and raw_line.startswith("+"):
            cur_added.append(raw_line[1:])

    flush()
    if not operations:
        return [], "fail-closed: apply_patch contains no valid file operations"
    return operations, None


def _resolve_path_candidate(raw_path: str, base_cwd: Path) -> Path:
    expanded = os.path.expanduser(raw_path)
    p = Path(expanded)
    if not p.is_absolute():
        p = base_cwd / p
    return p.resolve(strict=False)


def _check_path_allowed(resolved: Path, allowed_roots: list[Path], raw_label: str) -> str | None:
    for forbidden in _forbidden_roots():
        if _is_under(resolved, forbidden):
            return f"Workspace boundary violation: path '{raw_label}' resolves inside forbidden location '{forbidden}'."
    if not any(_is_under(resolved, root) for root in allowed_roots):
        roots_text = ", ".join(str(r) for r in allowed_roots)
        return (
            f"Workspace boundary violation: path '{raw_label}' resolves to '{resolved}', "
            f"outside allowed workspace ({roots_text})."
        )
    return None


def _is_inside_swf_dir(resolved: Path, allowed_roots: list[Path]) -> bool:
    for root in allowed_roots:
        if _is_under(resolved, root):
            rel = resolved.relative_to(root)
            if ".swf" in rel.parts:
                swf_idx = rel.parts.index(".swf")
                if swf_idx >= len(rel.parts) - 1:
                    continue
                if swf_idx == 0:
                    return True
                swf_parent = root.joinpath(*rel.parts[:swf_idx])
                if (swf_parent / ".git").exists():
                    return True
    return False


def _split_shell_segments(command: str) -> list[str]:
    """Split a shell command on unquoted &&, ||, ;, |, &, or newline separators."""
    segments: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False

    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in ";\n":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            if ch in "&|" and i + 1 < n and command[i + 1] == ch:
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 2
                continue
            if ch == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf = []
                i += 1
                continue
            if ch == "&":
                # Keep >& and &> redirection operators intact; split on background &.
                prev_ch = command[i - 1] if i > 0 else ""
                next_ch = command[i + 1] if i + 1 < n else ""
                if prev_ch != ">" and next_ch != ">":
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf = []
                    i += 1
                    continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _strip_grouping_punctuation(seg: str) -> str:
    """Strip leading/trailing subshell/grouping punctuation around a shell segment."""
    s = seg.strip()
    changed = True
    while changed and s:
        changed = False
        while s and s[0] in "({! \t":
            s = s[1:].lstrip()
            changed = True
        while s and s[-1] in ")} \t":
            s = s[:-1].rstrip()
            changed = True
    return s


def _tokenize_segment(seg: str) -> tuple[list[str], bool]:
    """Tokenize a shell segment after stripping grouping punctuation. Returns (tokens, parse_ok)."""
    cleaned = _strip_grouping_punctuation(seg)
    if not cleaned:
        return [], True
    try:
        raw_tokens = shlex.split(cleaned, posix=True)
        parse_ok = True
    except ValueError:
        raw_tokens = cleaned.split()
        parse_ok = False
    # Strip residual leading/trailing grouping characters attached to boundary tokens.
    tokens: list[str] = []
    for tok in raw_tokens:
        t = tok
        if not tokens:
            t = t.lstrip("({!")
        t_clean = t.rstrip(")}")
        if t_clean:
            tokens.append(t_clean)
    return tokens, parse_ok


def _unwrap_command_tokens(tokens: list[str]) -> list[str]:
    """Strip shell control keywords, env assignments, and command wrappers from token head."""
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in SHELL_CONTROL_KEYWORDS:
            i += 1
            continue
        if ENV_ASSIGN_RE.match(tok):
            i += 1
            continue

        base = Path(tok).name
        if base == "env":
            i += 1
            while i < n:
                t = tokens[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-u", "-C", "-S", "--unset", "--chdir"}:
                    i += 2
                    continue
                if t.startswith("-") or ENV_ASSIGN_RE.match(t):
                    i += 1
                    continue
                break
            continue

        if base in {"command", "builtin", "nohup", "time"}:
            i += 1
            while i < n and tokens[i].startswith("-"):
                if tokens[i] == "--":
                    i += 1
                    break
                i += 1
            continue

        if base == "nice":
            i += 1
            while i < n:
                t = tokens[i]
                if t == "--":
                    i += 1
                    break
                if t == "-n":
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue

        if base == "exec":
            i += 1
            while i < n:
                t = tokens[i]
                if t == "--":
                    i += 1
                    break
                if t == "-a":
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue

        if base == "timeout":
            i += 1
            while i < n:
                t = tokens[i]
                if t == "--":
                    i += 1
                    break
                if t in {"-k", "-s", "--kill-after", "--signal"}:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                # Skip mandatory <duration> argument.
                i += 1
                break
            continue

        if base == "xargs":
            i += 1
            value_flags = {"-I", "-L", "-n", "-P", "-s", "-d", "-E", "-a", "--max-args", "--max-procs", "--replace", "--delimiter"}
            while i < n:
                t = tokens[i]
                if t == "--":
                    i += 1
                    break
                if t in value_flags:
                    i += 2
                    continue
                if t.startswith("-"):
                    i += 1
                    continue
                break
            continue

        break

    return tokens[i:]


def _normalize_segment(seg: str) -> tuple[list[str], bool]:
    tokens, parse_ok = _tokenize_segment(seg)
    return _unwrap_command_tokens(tokens), parse_ok


def _extract_balanced_paren(command: str, start: int) -> tuple[str, int]:
    """Extract content from start until matching closing ')'. Returns (text, end_index)."""
    n = len(command)
    depth = 1
    j = start
    s_in_single = False
    s_in_double = False
    while j < n and depth > 0:
        c = command[j]
        if c == "\\" and not s_in_single and j + 1 < n:
            j += 2
            continue
        if c == "'" and not s_in_double:
            s_in_single = not s_in_single
        elif c == '"' and not s_in_single:
            s_in_double = not s_in_double
        elif not s_in_single and not s_in_double:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    break
        j += 1
    return command[start:j].strip(), j


def _has_process_substitution(command: str) -> bool:
    """Return True if command contains unquoted process substitution <(...) or >(...)."""
    i = 0
    n = len(command)
    in_single = False
    in_double = False
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and not in_double:
            if ch in "<>" and i + 1 < n and command[i + 1] == "(":
                return True
        i += 1
    return False


def _extract_command_substitutions(command: str) -> list[str]:
    """Extract inner command strings from $(...), <(...), >(...), and backticks."""
    inner: list[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False

    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single:
            if ch == "$" and i + 1 < n and command[i + 1] == "(":
                # Skip arithmetic $(( ... ))
                if i + 2 < n and command[i + 2] == "(":
                    i += 3
                    continue
                extracted, end_j = _extract_balanced_paren(command, i + 2)
                if extracted:
                    inner.append(extracted)
                i = end_j + 1
                continue
            if not in_double and ch in "<>" and i + 1 < n and command[i + 1] == "(":
                extracted, end_j = _extract_balanced_paren(command, i + 2)
                if extracted:
                    inner.append(extracted)
                i = end_j + 1
                continue
            if ch == "`":
                start = i + 1
                j = start
                while j < n:
                    if command[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if command[j] == "`":
                        break
                    j += 1
                extracted = command[start:j].strip()
                if extracted:
                    inner.append(extracted)
                i = j + 1
                continue
        i += 1

    return inner


def _extract_shell_c_scripts(command: str) -> list[str]:
    """Extract script arguments passed to bash/sh/zsh -c '...' across segments."""
    scripts: list[str] = []
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        exe = Path(tokens[0]).name.lower()
        if exe not in SHELL_EXECUTABLES:
            continue
        rest = tokens[1:]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                break
            if tok == "-o" or tok == "+o":
                i += 2
                continue
            if tok == "-c":
                if i + 1 < len(rest):
                    scripts.append(rest[i + 1])
                break
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                if i + 1 < len(rest):
                    scripts.append(rest[i + 1])
                break
            if not tok.startswith("-") and not tok.startswith("+"):
                break
            i += 1
    return scripts


def _expand_shell_commands(command: str) -> tuple[list[str], str | None]:
    """Return command and all recursively nested inner commands (bash -c, $(...), backticks)."""
    expanded: list[str] = []
    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(command, 0)]

    while queue:
        cur, depth = queue.pop(0)
        if depth > MAX_SHELL_RECURSION:
            return [], "fail-closed: shell command nesting depth exceeded"
        if cur in seen:
            continue
        seen.add(cur)
        expanded.append(cur)

        for sub in _extract_command_substitutions(cur):
            if sub not in seen:
                queue.append((sub, depth + 1))
        for script in _extract_shell_c_scripts(cur):
            if script not in seen:
                queue.append((script, depth + 1))

    return expanded, None


def _scan_secrets(text: str) -> list[str]:
    hits: list[str] = []
    for pattern, label in SECRET_PATTERNS:
        if pattern.search(text):
            hits.append(label)
    return hits


def _scan_authorship(text: str) -> list[str]:
    hits: list[str] = []
    for pattern, label in AUTHORSHIP_PATTERNS:
        if pattern.search(text):
            hits.append(label)
    return hits


def _redact_secrets(text: str) -> str:
    redacted = text
    for pattern, _label in SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def _check_rm_dangerous(command: str) -> str | None:
    """Detect recursive rm targeting /, ~, $HOME, or .. across normalized segments."""
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        cmd = Path(tokens[0]).name
        if cmd != "rm":
            continue
        flags = tokens[1:]
        recursive = False
        targets: list[str] = []
        end_opts = False
        for tok in flags:
            if not end_opts and tok == "--":
                end_opts = True
                continue
            if not end_opts and tok.startswith("--"):
                if tok == "--recursive":
                    recursive = True
                continue
            if not end_opts and tok.startswith("-") and len(tok) > 1:
                if "r" in tok.lower():
                    recursive = True
                continue
            targets.append(tok)
        if not recursive:
            continue
        for tgt in targets:
            norm = tgt.rstrip("/") if tgt != "/" else "/"
            if (
                norm in {"/", "/*", "~", "$HOME", "${HOME}", ".."}
                or tgt.startswith("~/")
                or tgt.startswith("../")
                or tgt.startswith("$HOME/")
                or tgt.startswith("${HOME}/")
                or norm in {"/etc", "/home", "/usr", "/var", "/bin", "/lib", "/root"}
            ):
                return f"Dangerous command blocked: recursive rm targeting '{tgt}'."
    return None


def _check_pip_global_install(command: str) -> str | None:
    """Block pip install unless invoked via a project-local venv binary."""
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        exe = tokens[0]
        rest = tokens[1:]
        exe_norm = exe.replace("\\", "/")
        is_venv_exe = "/.venv/bin/" in exe_norm or exe_norm.startswith(".venv/bin/") or "/venv/bin/" in exe_norm or exe_norm.startswith("venv/bin/")
        exe_base = Path(exe).name

        if exe_base in {"pip", "pip3"} and "install" in rest:
            if not is_venv_exe:
                return "Dangerous command blocked: global pip install outside .venv is forbidden."
        if exe_base in {"python", "python3"} or re.fullmatch(r"python3\.\d+", exe_base):
            for i in range(len(rest) - 2):
                if rest[i] == "-m" and rest[i + 1] == "pip" and rest[i + 2] == "install":
                    if not is_venv_exe:
                        return "Dangerous command blocked: python -m pip install outside .venv is forbidden."
    return None


def _check_git_clean_split_flags(command: str) -> str | None:
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        git_idx = _find_command_token(tokens, "git")
        if git_idx is None:
            continue
        sub_idx, sub = _git_subcommand(tokens, git_idx)
        if sub != "clean":
            continue
        short_flags = ""
        has_force = False
        has_dir = False
        has_ignored = False
        for tok in tokens[sub_idx + 1 :]:
            if tok == "--force":
                has_force = True
            elif tok.startswith("-") and not tok.startswith("--"):
                short_flags += tok[1:]
        if "f" in short_flags:
            has_force = True
        if "d" in short_flags:
            has_dir = True
        if "x" in short_flags:
            has_ignored = True
        if has_force and has_dir and has_ignored:
            return "Dangerous command blocked: destructive git clean -fdx."
    return None


def _find_command_token(tokens: list[str], cmd_name: str) -> int | None:
    unwrapped = _unwrap_command_tokens(tokens)
    if not unwrapped:
        return None
    if Path(unwrapped[0]).name == cmd_name:
        return len(tokens) - len(unwrapped)
    return None


def _git_subcommand(tokens: list[str], git_idx: int) -> tuple[int, str | None]:
    """Return (index, subcommand) skipping global git flags like -C <dir> or -c k=v."""
    i = git_idx + 1
    takes_value = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
    while i < len(tokens):
        tok = tokens[i]
        if tok in takes_value:
            i += 2
            continue
        if tok.startswith("--git-dir=") or tok.startswith("--work-tree=") or tok.startswith("-C"):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return i, tok
    return i, None


def _git_target_dir(tokens: list[str], git_idx: int, base_cwd: Path) -> Path:
    i = git_idx + 1
    target = base_cwd
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            target = _resolve_path_candidate(tokens[i + 1], target)
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            target = _resolve_path_candidate(tok[2:], target)
            i += 1
            continue
        if not tok.startswith("-"):
            break
        i += 1
    return target


def _current_git_branch(repo_dir: Path) -> str | None:
    """Fast detection of current git branch name."""
    if not repo_dir.exists():
        return None
    git_top = _find_git_top_level(repo_dir)
    if git_top is not None:
        dot_git = git_top / ".git"
        if dot_git.is_dir():
            head_file = dot_git / "HEAD"
            try:
                head_text = head_file.read_text(encoding="utf-8").strip()
                if head_text.startswith("ref: refs/heads/"):
                    return head_text[len("ref: refs/heads/") :]
            except OSError:
                pass
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
        timeout=3,
    )
    if proc.returncode == 0:
        return proc.stdout.strip()
    return None


def _check_pipe_to_shell(command: str) -> str | None:
    """Block piping directly into a shell interpreter (e.g. curl ... | sh, ... | bash)."""
    clauses: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in ";\n":
                clauses.append("".join(buf))
                buf = []
                i += 1
                continue
            if ch in "&|" and i + 1 < n and command[i + 1] == ch:
                clauses.append("".join(buf))
                buf = []
                i += 2
                continue
        buf.append(ch)
        i += 1
    if buf:
        clauses.append("".join(buf))

    for clause in clauses:
        stages: list[str] = []
        sbuf: list[str] = []
        j = 0
        m = len(clause)
        s_single = False
        s_double = False
        while j < m:
            c = clause[j]
            if c == "\\" and not s_single and j + 1 < m:
                sbuf.append(c)
                sbuf.append(clause[j + 1])
                j += 2
                continue
            if c == "'" and not s_double:
                s_single = not s_single
                sbuf.append(c)
                j += 1
                continue
            if c == '"' and not s_single:
                s_double = not s_double
                sbuf.append(c)
                j += 1
                continue
            if not s_single and not s_double and c == "|":
                stages.append("".join(sbuf))
                sbuf = []
                j += 1
                continue
            sbuf.append(c)
            j += 1
        if sbuf:
            stages.append("".join(sbuf))

        for stage in stages[1:]:
            tokens, _ = _normalize_segment(stage)
            if tokens and Path(tokens[0]).name.lower() in SHELL_EXECUTABLES:
                return f"Dangerous command blocked: piping directly into shell interpreter '{tokens[0]}' is forbidden."
    return None


def _check_xargs_rm(command: str) -> str | None:
    """Block destructive xargs rm -rf / recursive xargs rm invocations."""
    for seg in _split_shell_segments(command):
        raw_tokens, _ = _tokenize_segment(seg)
        if not raw_tokens:
            continue
        # Find xargs in segment tokens (before wrapper stripping removes xargs).
        x_idx = next((k for k, t in enumerate(raw_tokens) if Path(t).name == "xargs"), None)
        if x_idx is None:
            continue
        unwrapped = _unwrap_command_tokens(raw_tokens[x_idx:])
        if not unwrapped or Path(unwrapped[0]).name != "rm":
            continue
        rm_args = unwrapped[1:]
        has_r = any(
            t == "--recursive" or (t.startswith("-") and not t.startswith("--") and "r" in t[1:].lower())
            for t in rm_args
        )
        has_f = any(
            t == "--force" or (t.startswith("-") and not t.startswith("--") and "f" in t[1:].lower())
            for t in rm_args
        )
        if has_r and has_f:
            return "Dangerous command blocked: destructive xargs rm -rf is forbidden."
        if has_r and any(
            tok in {"/", "~", "$HOME", "${HOME}", ".."}
            or tok.startswith(("/", "~/", "../", "$HOME/", "${HOME}/"))
            for tok in rm_args
        ):
            return "Dangerous command blocked: destructive xargs rm targeting sensitive/parent path is forbidden."
    return None


def _check_find_delete_outside(command: str, base_cwd: Path, allowed_roots: list[Path]) -> str | None:
    """Block find -delete/-exec/-execdir/-ok/-okdir when any search root resolves outside the allowed workspace."""
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens or Path(tokens[0]).name != "find":
            continue
        rest = tokens[1:]
        if not any(flag in rest for flag in ("-delete", "-exec", "-execdir", "-ok", "-okdir")):
            continue
        roots: list[str] = []
        for tok in rest:
            if tok.startswith("-") or tok in {"(", ")", "!", ","}:
                break
            roots.append(tok)
        if not roots:
            roots = ["."]
        for r in roots:
            resolved = _resolve_path_candidate(r, base_cwd)
            if _check_path_allowed(resolved, allowed_roots, r) is not None:
                return f"Dangerous command blocked: find action targeting '{r}' outside workspace."
    return None


def _check_dynamic_command_word(command: str) -> str | None:
    """Block dynamic command-word substitution (token 0 starting with $(, `, or $)."""
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        head = tokens[0]
        if head.startswith(("$", "`")):
            return f"Dangerous command blocked: Dynamic command-word substitution is blocked ('{head}')."
    return None


def _check_dangerous_commands(
    command: str,
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    for pattern, label in DANGEROUS_COMMAND_RULES:
        if pattern.search(command):
            return f"Dangerous command blocked: {label}."

    for pattern, label in _sensitive_shell_path_rules():
        if pattern.search(command):
            return f"Workspace boundary violation: {label} is forbidden in shell commands."

    pipe_err = _check_pipe_to_shell(command)
    if pipe_err:
        return pipe_err

    xargs_err = _check_xargs_rm(command)
    if xargs_err:
        return xargs_err

    find_err = _check_find_delete_outside(command, base_cwd, allowed_roots)
    if find_err:
        return find_err

    # Check normalized/unwrapped segment heads so wrappers like `nohup pkill foo`,
    # `(sudo ls)`, `timeout 5 eval ...`, or `if true; then apt-get ...; fi` are always caught.
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        exe = Path(tokens[0]).name
        rest = tokens[1:]
        if exe == "sudo":
            return "Dangerous command blocked: privilege escalation via sudo."
        if exe == "su" and rest and (rest[0] in {"-", "--login", "root"}):
            return "Dangerous command blocked: privilege escalation via su."
        if exe in {"pkill", "killall"}:
            return "Dangerous command blocked: name-based process termination (pkill/killall)."
        if exe in {"apt", "apt-get", "snap"}:
            return "Dangerous command blocked: system package manager command."
        if exe == "eval":
            return "Dangerous command blocked: dynamic shell evaluation via eval."
        if exe in {"shutdown", "reboot", "poweroff", "halt"}:
            return f"Dangerous command blocked: system power command '{exe}' is forbidden."
        if exe == "systemctl":
            verb = next((t for t in rest if not t.startswith("-")), "")
            if verb in {"start", "stop", "restart", "enable", "disable", "mask", "poweroff", "reboot", "halt"}:
                return f"Dangerous command blocked: systemctl state mutation '{verb}' is forbidden."
        if exe == "mkfs" or exe.startswith("mkfs."):
            return f"Dangerous command blocked: filesystem format command '{exe}' is forbidden."
        if exe == "dd":
            for tok in rest:
                if tok.startswith("of=/dev/") and tok != "of=/dev/null":
                    return f"Dangerous command blocked: raw device write via dd ({tok}) is forbidden."
        if exe == "chmod":
            for tok in rest:
                if not tok.startswith("-") and re.fullmatch(r"0?[0-7]?777", tok):
                    return "Dangerous command blocked: world-writable chmod 777 is forbidden."
        if exe == "npm":
            has_global = any(t in {"-g", "--global"} for t in rest)
            has_install = any(t in {"install", "i"} for t in rest)
            if has_global and has_install:
                return "Dangerous command blocked: global npm install."
        if exe == "git":
            sub_idx, sub = _git_subcommand(tokens, 0)
            if sub == "reset" and any(t == "--hard" for t in tokens[sub_idx + 1 :]):
                return "Dangerous command blocked: destructive git reset --hard."

    rm_err = _check_rm_dangerous(command)
    if rm_err:
        return rm_err

    pip_err = _check_pip_global_install(command)
    if pip_err:
        return pip_err

    clean_err = _check_git_clean_split_flags(command)
    if clean_err:
        return clean_err

    return None


def _push_targets_protected(push_args: list[str], current_branch: str | None) -> bool:
    """Return True if git push args target main/master explicitly or implicitly."""
    positionals: list[str] = []
    skip_next = False
    value_flags = {"--repo", "--receive-pack", "--exec", "-o", "--push-option", "--signed"}
    for tok in push_args:
        if skip_next:
            skip_next = False
            continue
        if tok in value_flags:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        positionals.append(tok)

    # positionals: [] or [remote] or [remote, refspec, ...]
    refspecs = positionals[1:] if len(positionals) >= 2 else []
    if not refspecs:
        # Also handle `git push main` edge case or implicit current branch push
        if len(positionals) == 1 and positionals[0] in PROTECTED_BRANCHES:
            return True
        return current_branch in PROTECTED_BRANCHES

    for spec in refspecs:
        clean_spec = spec.lstrip("+")
        if ":" in clean_spec:
            src, dst = clean_spec.split(":", 1)
            dst_branch = dst.removeprefix("refs/heads/")
            if dst_branch in PROTECTED_BRANCHES:
                return True
            if not dst_branch and src in PROTECTED_BRANCHES:
                return True
        else:
            branch = clean_spec.removeprefix("refs/heads/")
            if branch in PROTECTED_BRANCHES:
                return True
            if branch == "HEAD" and current_branch in PROTECTED_BRANCHES:
                return True
    return False


def _check_git_push_and_branch(command: str, base_cwd: Path) -> str | None:
    allow_main = os.environ.get("SWF_ALLOW_MAIN_COMMIT") == "1"
    effective_cwd = base_cwd
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        if len(tokens) >= 2 and tokens[0] == "cd" and not tokens[1].startswith("-"):
            effective_cwd = _resolve_path_candidate(tokens[1], effective_cwd)
            continue
        git_idx = _find_command_token(tokens, "git")
        if git_idx is None:
            continue
        sub_idx, sub = _git_subcommand(tokens, git_idx)
        if sub is None:
            continue
        sub_args = tokens[sub_idx + 1 :]
        target_dir = _git_target_dir(tokens, git_idx, effective_cwd)

        if sub == "commit":
            # Scan commit message arguments for authorship trailers.
            auth_hits = _scan_authorship(seg)
            if auth_hits:
                return f"Authorship policy violation in git commit: {', '.join(auth_hits)}."
            if not allow_main:
                branch = _current_git_branch(target_dir)
                if branch in PROTECTED_BRANCHES:
                    return (
                        f"Protected branch guard: cannot run git commit directly on '{branch}'. "
                        "SWF work must run on a feature branch such as swf/<slug>."
                    )

        if sub == "push":
            has_force = any(
                t in {"-f", "--force"} or (t.startswith("-") and not t.startswith("--") and "f" in t[1:])
                for t in sub_args
            )
            has_lease = any(t == "--force-with-lease" or t.startswith("--force-with-lease=") for t in sub_args)
            branch = _current_git_branch(target_dir)
            targets_protected = _push_targets_protected(sub_args, branch)

            if has_force:
                return "Dangerous command blocked: git push --force / -f is forbidden."
            if has_lease and targets_protected:
                return "Dangerous command blocked: git push --force-with-lease to main/master is forbidden."
            if not allow_main and targets_protected:
                return (
                    "Protected branch guard: cannot push directly to main/master. "
                    "SWF work must run on a feature branch such as swf/<slug>."
                )

    return None


def _locate_active_state(event_cwd: Path | None, bundle_root: Path) -> tuple[Path | None, dict[str, Any] | None]:
    """Locate and load active state.json from cwd, current_target.json, or bundle_root."""
    candidate_repos: list[tuple[Path, str | None]] = []

    if event_cwd is not None:
        if (event_cwd / ".swf" / "current_run").is_file():
            candidate_repos.append((event_cwd, None))
        git_top = _find_git_top_level(event_cwd)
        if git_top is not None and git_top != event_cwd and (git_top / ".swf" / "current_run").is_file():
            candidate_repos.append((git_top, None))

    target = _read_current_target(bundle_root)
    if target is not None:
        candidate_repos.append((Path(target["repo_root"]), target.get("run_id")))

    if (bundle_root / ".swf" / "current_run").is_file():
        candidate_repos.append((bundle_root, None))

    seen: set[Path] = set()
    for repo, hint_run_id in candidate_repos:
        repo_res = repo.resolve()
        if repo_res in seen:
            continue
        seen.add(repo_res)
        run_id = hint_run_id
        current_file = repo_res / ".swf" / "current_run"
        if not run_id and current_file.is_file():
            try:
                run_id = current_file.read_text(encoding="utf-8").strip()
            except OSError:
                continue
        if not run_id or ".." in run_id or "/" in run_id or "\\" in run_id:
            continue
        state_path = repo_res / ".swf" / "runs" / run_id / "state.json"
        if not state_path.is_file():
            continue
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return state_path, None
        if isinstance(data, dict):
            return state_path, data
        return state_path, None

    return None, None


def _is_gh_pr_merge(command: str) -> bool:
    for seg in _split_shell_segments(command):
        tokens, _ = _normalize_segment(seg)
        if not tokens:
            continue
        gh_idx = _find_command_token(tokens, "gh")
        if gh_idx is None:
            continue
        rest: list[str] = []
        skip_next = False
        for tok in tokens[gh_idx + 1 :]:
            if skip_next:
                skip_next = False
                continue
            if tok in {"-R", "--repo"}:
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            rest.append(tok)
            if len(rest) >= 2:
                break
        if len(rest) >= 2 and rest[0] == "pr" and rest[1] == "merge":
            return True
    return False


def _check_pr_merge_gate(command: str, event_cwd: Path | None, bundle_root: Path) -> str | None:
    if not _is_gh_pr_merge(command):
        return None

    state_path, state = _locate_active_state(event_cwd, bundle_root)
    if state_path is None or state is None:
        return (
            "Unverified PR merge blocked: no valid active SWF state.json found. "
            "Complete all milestones and Stage 4 verification checks before merging."
        )

    missing: list[str] = []
    milestones = state.get("milestones")
    if not isinstance(milestones, list) or len(milestones) == 0:
        missing.append("milestones list is empty")
    else:
        incomplete = [
            f"M{m.get('id', '?')}({m.get('phase', 'unknown')})"
            for m in milestones
            if not isinstance(m, dict) or m.get("phase") != "done"
        ]
        if incomplete:
            missing.append(f"incomplete milestones: {', '.join(incomplete)}")

    pr = state.get("pr")
    if not isinstance(pr, dict):
        missing.append("pr state object is missing")
    else:
        if pr.get("copilot_approved") is not True:
            missing.append("pr.copilot_approved is not true")
        unresolved = pr.get("unresolved_threads")
        if isinstance(unresolved, bool) or not isinstance(unresolved, int) or unresolved != 0:
            missing.append(f"pr.unresolved_threads is {unresolved!r} (must be 0)")
        if pr.get("ci_passed") is not True:
            missing.append("pr.ci_passed is not true")

    if missing:
        return "Unverified PR merge blocked: " + "; ".join(missing) + "."
    return None


def _extract_unquoted_redirection_targets(command: str) -> list[str]:
    """Extract file targets of unquoted shell output redirections (> / >>)."""
    targets: list[str] = []
    i = 0
    n = len(command)
    in_single = False
    in_double = False

    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if in_single or in_double:
            i += 1
            continue

        if ch == ">":
            # Skip >> second char
            j = i + 1
            if j < n and command[j] == ">":
                j += 1
            elif j < n and command[j] == "|":
                j += 1
            # Check fd duplication like >&2, >&1, >&-
            if j < n and command[j] == "&":
                k = j + 1
                while k < n and command[k].isspace():
                    k += 1
                start = k
                while k < n and command[k] not in " \t\n;|&()<>":
                    k += 1
                tok = command[start:k]
                if tok in {"-", "0", "1", "2", "3"}:
                    i = k
                    continue
                if tok:
                    targets.append(tok)
                i = k
                continue

            while j < n and command[j] in " \t":
                j += 1
            if j >= n:
                break
            # Parse target token (respecting quotes)
            buf: list[str] = []
            q: str | None = None
            while j < n:
                c = command[j]
                if q is not None:
                    if c == q:
                        q = None
                    else:
                        buf.append(c)
                    j += 1
                else:
                    if c in "'\"":
                        q = c
                        j += 1
                    elif c in " \t\n;|&()<>":
                        break
                    else:
                        buf.append(c)
                        j += 1
            tgt = "".join(buf)
            if tgt:
                targets.append(tgt)
            i = j
            continue

        i += 1

    return targets


def _strip_unquoted_redirections(segment: str) -> str:
    """Remove unquoted output/fd redirections (> / >> / 2>&1 / &>) from a shell segment."""
    out: list[str] = []
    i = 0
    n = len(segment)
    in_single = False
    in_double = False

    while i < n:
        ch = segment[i]
        if ch == "\\" and not in_single and i + 1 < n:
            out.append(ch)
            out.append(segment[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            out.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            out.append(ch)
            i += 1
            continue
        if in_single or in_double:
            out.append(ch)
            i += 1
            continue

        # Detect optional fd digit or '&' immediately before '>'
        if ch == ">" or (
            ch in "0123456789&"
            and i + 1 < n
            and segment[i + 1] == ">"
            and (i == 0 or segment[i - 1] in " \t;|&()")
        ):
            j = i + 1 if ch != ">" else i
            # Advance past '>' / '>>' / '>|'
            j += 1
            if j < n and segment[j] in ">|":
                j += 1
            if j < n and segment[j] == "&":
                j += 1
                while j < n and segment[j] in " \t":
                    j += 1
                while j < n and segment[j] not in " \t\n;|&()<>":
                    j += 1
                out.append(" ")
                i = j
                continue
            while j < n and segment[j] in " \t":
                j += 1
            q: str | None = None
            while j < n:
                c = segment[j]
                if q is not None:
                    if c == q:
                        q = None
                    j += 1
                else:
                    if c in "'\"":
                        q = c
                        j += 1
                    elif c in " \t\n;|&()<>":
                        break
                    else:
                        j += 1
            out.append(" ")
            i = j
            continue

        out.append(ch)
        i += 1

    return "".join(out).strip()


def _is_python_exe(raw_exe: str) -> bool:
    base = Path(raw_exe).name.lower()
    if not (base in {"python", "python3"} or re.fullmatch(r"python3(?:\.\d+)?", base)):
        return False
    # Never allow a python binary living inside .swf/.
    if ".swf" in Path(raw_exe).parts:
        return False
    return True


def _is_safe_bare_or_system_exe(raw_exe: str, exe_name: str) -> bool:
    if raw_exe == exe_name:
        return True
    norm = raw_exe.replace("\\", "/")
    return norm in {
        f"/usr/bin/{exe_name}",
        f"/bin/{exe_name}",
        f"/usr/local/bin/{exe_name}",
        f"/opt/homebrew/bin/{exe_name}",
    }


def _validate_swf_ctl_invocation(
    role: str,
    script_arg: str,
    ctl_args: list[str],
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    """Validate that script_arg resolves to workspace scripts/swf_ctl.py and subcommand is permitted for role."""
    resolved = _resolve_path_candidate(script_arg, base_cwd)
    if _check_path_allowed(resolved, allowed_roots, script_arg) is not None:
        return (
            f"Role confinement violation ({role}): swf_ctl.py path '{script_arg}' "
            "resolves outside allowed workspace."
        )
    if _is_inside_swf_dir(resolved, allowed_roots) or resolved.name != "swf_ctl.py" or resolved.parent.name != "scripts":
        return (
            f"Role confinement violation ({role}): script '{script_arg}' is blocked; "
            "only workspace 'scripts/swf_ctl.py' may be executed."
        )

    subcmd = None
    skip_next = False
    for tok in ctl_args:
        if skip_next:
            skip_next = False
            continue
        if tok in {"--repo", "--run-id"}:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        subcmd = tok
        break

    allowed_subs = ROLE_ALLOWED_CTL_SUBCOMMANDS.get(role, set())
    if subcmd is None or subcmd not in allowed_subs:
        return (
            f"Role confinement violation ({role}): swf_ctl.py subcommand '{subcmd or ''}' "
            f"is not permitted for {role} (allowed: {', '.join(sorted(allowed_subs))})."
        )
    return None


def _check_restricted_git(
    role: str,
    tokens: list[str],
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    """Strict allowlist for read-only git subcommands under restricted roles."""
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--no-pager":
            i += 1
            continue
        if tok == "-C":
            if i + 1 >= n:
                return f"Role confinement violation ({role}): incomplete git -C flag."
            target = _resolve_path_candidate(tokens[i + 1], base_cwd)
            if _check_path_allowed(target, allowed_roots, tokens[i + 1]) is not None:
                return f"Role confinement violation ({role}): git -C target '{tokens[i + 1]}' is outside workspace."
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            target = _resolve_path_candidate(tok[2:], base_cwd)
            if _check_path_allowed(target, allowed_roots, tok[2:]) is not None:
                return f"Role confinement violation ({role}): git -C target '{tok[2:]}' is outside workspace."
            i += 1
            continue
        if tok.startswith("-"):
            return (
                f"Role confinement violation ({role}): git global flag '{tok}' is not allowed; "
                "only '--no-pager' and '-C <workspace-dir>' are permitted."
            )
        break

    if i >= n:
        return f"Role confinement violation ({role}): missing git subcommand."

    sub = tokens[i]
    sub_args = tokens[i + 1 :]
    if sub not in RESTRICTED_GIT_READONLY_SUBS:
        return (
            f"Role confinement violation ({role}): git subcommand 'git {sub}' is blocked; "
            f"only read-only subcommands ({', '.join(sorted(RESTRICTED_GIT_READONLY_SUBS))}) are permitted."
        )

    for arg in sub_args:
        if arg in {"--ext-diff", "--textconv", "--output", "-o"} or arg.startswith("--output=") or arg.startswith("--exec="):
            return f"Role confinement violation ({role}): git flag '{arg}' is blocked."

    if sub == "branch":
        allowed_branch_flags = {
            "--show-current",
            "-a",
            "--all",
            "-r",
            "--remotes",
            "--list",
            "-l",
            "-v",
            "-vv",
            "--verbose",
            "--contains",
            "--no-contains",
            "--merged",
            "--no-merged",
        }
        value_branch_flags = {"--contains", "--no-contains", "--merged", "--no-merged"}
        j = 0
        while j < len(sub_args):
            a = sub_args[j]
            if a in value_branch_flags:
                j += 2
                continue
            if any(a.startswith(f"{vf}=") for vf in value_branch_flags):
                j += 1
                continue
            if a in allowed_branch_flags:
                j += 1
                continue
            return (
                f"Role confinement violation ({role}): 'git branch {a}' is blocked; "
                "only read-only branch listing/query flags are permitted."
            )

    return None


def _check_restricted_gh(role: str, tokens: list[str]) -> str | None:
    """Strict allowlist for read-only gh subcommands under restricted roles."""
    pos: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"-R", "--repo"}:
            i += 2
            continue
        if tok.startswith("--repo="):
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos.append(tok)
        if len(pos) >= 2:
            break
        i += 1

    if len(pos) >= 2 and (pos[0], pos[1]) in RESTRICTED_GH_READONLY_SUBS:
        return None
    if len(pos) >= 1 and (pos[0],) in RESTRICTED_GH_READONLY_SUBS:
        return None
    sub_desc = " ".join(pos) if pos else "<none>"
    return f"Role confinement violation ({role}): 'gh {sub_desc}' is blocked; only read-only gh queries are permitted."


def _check_restricted_env_assignment(role: str, token: str) -> str | None:
    """Allow only exact allowlisted env names with scalar path-free values under restricted roles."""
    var_name, var_val = token.split("=", 1)
    if var_name not in RESTRICTED_ALLOWED_ENV_EXACT:
        return (
            f"Role confinement violation ({role}): environment variable '{var_name}' "
            "is not in the restricted-role env allowlist."
        )
    if ".swf" in var_val or "/tmp" in var_val or ".." in var_val:
        return (
            f"Role confinement violation ({role}): environment value for '{var_name}' "
            "must be a simple scalar value without paths."
        )
    if var_name == "TZ":
        if len(var_val) > 64 or var_val.startswith("/") or not RESTRICTED_TZ_VALUE_RE.fullmatch(var_val):
            return (
                f"Role confinement violation ({role}): environment value for 'TZ' "
                "must be a valid IANA timezone identifier (e.g. UTC or America/New_York)."
            )
        try:
            ZoneInfo(var_val)
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            return (
                f"Role confinement violation ({role}): unknown IANA timezone '{var_val}' for 'TZ'."
            )
        return None
    if not RESTRICTED_ENV_VALUE_RE.fullmatch(var_val):
        return (
            f"Role confinement violation ({role}): environment value for '{var_name}' "
            "must be a simple scalar value without paths."
        )
    return None


def _check_workspace_non_swf_path(
    role: str,
    runner: str,
    raw_arg: str,
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    if ".swf" in raw_arg:
        return f"Role confinement violation ({role}): '{runner}' argument '{raw_arg}' must not reference '.swf'."
    # Allow pytest node ids like tests/test_foo.py::test_bar by checking the file part before '::'.
    file_part = raw_arg.split("::", 1)[0] if "::" in raw_arg else raw_arg
    resolved = _resolve_path_candidate(file_part, base_cwd)
    if _check_path_allowed(resolved, allowed_roots, file_part) is not None or _is_inside_swf_dir(resolved, allowed_roots):
        return (
            f"Role confinement violation ({role}): '{runner}' path '{raw_arg}' "
            "must resolve inside the workspace outside '.swf/'."
        )
    return None


def _check_restricted_readonly_util(
    role: str,
    exe: str,
    rest: list[str],
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    """Strict per-command flag and operand allowlist for Category A read-only utilities."""
    # grep / egrep / fgrep / rg
    if exe in {"grep", "egrep", "fgrep", "rg"}:
        has_pattern_flag = False
        positionals: list[str] = []
        i = 0
        after_dd = False
        while i < len(rest):
            tok = rest[i]
            if after_dd:
                positionals.append(tok)
                i += 1
                continue
            if tok == "--":
                after_dd = True
                i += 1
                continue
            if tok == "-e":
                if i + 1 >= len(rest):
                    return f"Role confinement violation ({role}): incomplete '{exe} -e'."
                has_pattern_flag = True
                i += 2
                continue
            if tok == "-g" or tok == "--glob" or tok == "--type":
                if i + 1 >= len(rest):
                    return f"Role confinement violation ({role}): incomplete '{exe} {tok}'."
                i += 2
                continue
            if tok == "--max-count":
                if i + 1 >= len(rest) or not rest[i + 1].isdigit():
                    return f"Role confinement violation ({role}): invalid '{exe} --max-count'."
                i += 2
                continue
            if tok in {"-A", "-B", "-C"}:
                if i + 1 >= len(rest) or not rest[i + 1].isdigit():
                    return f"Role confinement violation ({role}): invalid '{exe} {tok}'."
                i += 2
                continue
            if tok.startswith("-"):
                if (
                    re.fullmatch(r"-[inrRlcvwEFqoHhs]+", tok)
                    or re.fullmatch(r"-[ABC]\d+", tok)
                    or re.fullmatch(r"--glob=.*", tok)
                    or re.fullmatch(r"--type=[A-Za-z0-9_+-]+", tok)
                    or re.fullmatch(r"--max-count=\d+", tok)
                    or re.fullmatch(r"--color=(?:auto|always|never)", tok)
                    or tok in {
                        "--line-number",
                        "--ignore-case",
                        "--fixed-strings",
                        "--files-with-matches",
                        "--count",
                        "--quiet",
                        "--only-matching",
                        "--version",
                        "--help",
                    }
                ):
                    i += 1
                    continue
                return f"Role confinement violation ({role}): flag '{tok}' is not allowlisted for '{exe}'."
            positionals.append(tok)
            i += 1

        path_args = positionals if has_pattern_flag else positionals[1:]
        for p in path_args:
            resolved = _resolve_path_candidate(p, base_cwd)
            if _check_path_allowed(resolved, allowed_roots, p) is not None:
                return f"Role confinement violation ({role}): '{exe}' path '{p}' resolves outside workspace."
        return None

    # Simple non-file utilities
    if exe in {"echo", "printf"}:
        return None
    if exe in {"true", "false", "whoami"}:
        if rest:
            return f"Role confinement violation ({role}): arguments to '{exe}' are not allowlisted."
        return None
    if exe == "pwd":
        for tok in rest:
            if tok not in {"-P", "-L"}:
                return f"Role confinement violation ({role}): flag '{tok}' is not allowlisted for 'pwd'."
        return None
    if exe == "id":
        for tok in rest:
            if not re.fullmatch(r"-[ugnG]+", tok):
                return f"Role confinement violation ({role}): argument '{tok}' is not allowlisted for 'id'."
        return None
    if exe == "uname":
        for tok in rest:
            if not re.fullmatch(r"-[asnrvmpo]+", tok):
                return f"Role confinement violation ({role}): argument '{tok}' is not allowlisted for 'uname'."
        return None
    if exe == "date":
        for tok in rest:
            if tok in {"-u", "--utc"} or tok.startswith("+"):
                continue
            return f"Role confinement violation ({role}): argument '{tok}' is not allowlisted for 'date'."
        return None
    if exe == "which":
        for tok in rest:
            if tok == "-a":
                continue
            if tok.startswith("-") or "/" in tok or ".swf" in tok:
                return f"Role confinement violation ({role}): argument '{tok}' is not allowlisted for 'which'."
        return None
    if exe == "tr":
        positionals: list[str] = []
        for tok in rest:
            if tok.startswith("-") and not positionals:
                if not re.fullmatch(r"-[ds]+", tok):
                    return f"Role confinement violation ({role}): flag '{tok}' is not allowlisted for 'tr'."
            else:
                positionals.append(tok)
        if len(positionals) > 2:
            return f"Role confinement violation ({role}): too many operands for 'tr'."
        return None

    # File-reading utilities: NO --* long options except --, --version, --help; strict short flags.
    short_patterns: dict[str, re.Pattern[str]] = {
        "sort": re.compile(r"^(?:-[nrukbtfMshV]+|-k.+|-t.+)$"),
        "ls": re.compile(r"^-[lahtr1dFsS]+$"),
        "head": re.compile(r"^(?:-[ncqv]+|-[nc]\d+|-\d+)$"),
        "tail": re.compile(r"^(?:-[ncqv]+|-[nc]\d+|-\d+)$"),
        "wc": re.compile(r"^-[lwcL]+$"),
        "cat": re.compile(r"^-[nbETsA]+$"),
        "uniq": re.compile(r"^-[cdiu]+$"),
        "stat": re.compile(r"^-[Lc]+$"),
        "diff": re.compile(r"^(?:-[uUqrNwiBb]+|-U\d+)$"),
        "cut": re.compile(r"^-[fdcb].*$"),
    }
    value_flags_by_exe: dict[str, set[str]] = {
        "sort": {"-k", "-t"},
        "head": {"-n", "-c"},
        "tail": {"-n", "-c"},
        "stat": {"-c"},
        "diff": {"-U"},
        "cut": {"-f", "-d", "-c", "-b"},
    }
    pat = short_patterns.get(exe)
    if pat is None:
        return f"Role confinement violation ({role}): utility '{exe}' is not allowlisted."

    val_flags = value_flags_by_exe.get(exe, set())
    positionals = []
    i = 0
    after_dd = False
    while i < len(rest):
        tok = rest[i]
        if after_dd:
            positionals.append(tok)
            i += 1
            continue
        if tok == "--":
            after_dd = True
            i += 1
            continue
        if tok in {"--version", "--help"}:
            i += 1
            continue
        if tok.startswith("--"):
            return f"Role confinement violation ({role}): long option '{tok}' is not allowlisted for '{exe}'."
        if tok in val_flags:
            if i + 1 >= len(rest):
                return f"Role confinement violation ({role}): incomplete '{exe} {tok}'."
            i += 2
            continue
        if tok.startswith("-") and len(tok) > 1:
            if pat.fullmatch(tok):
                i += 1
                continue
            return f"Role confinement violation ({role}): flag '{tok}' is not allowlisted for '{exe}'."
        positionals.append(tok)
        i += 1

    if exe == "uniq" and len(positionals) > 1:
        return (
            f"Role confinement violation ({role}): 'uniq' accepts at most 1 file operand "
            "(2nd positional output file is blocked)."
        )

    for p in positionals:
        resolved = _resolve_path_candidate(p, base_cwd)
        if _check_path_allowed(resolved, allowed_roots, p) is not None:
            return f"Role confinement violation ({role}): '{exe}' path '{p}' resolves outside workspace."

    return None


def _check_restricted_runner_args(
    role: str,
    runner: str,
    args: list[str],
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    """Strict per-runner flag and positional argument allowlist for restricted roles."""
    for a in args:
        if ".swf" in a:
            return (
                f"Role confinement violation ({role}): '{runner}' argument '{a}' "
                "must not reference '.swf'."
            )

    if runner == "pytest":
        exact_flags = {"-v", "-vv", "-vvv", "-q", "-s", "-x", "-l", "--collect-only", "--co", "--no-header"}
        i = 0
        while i < len(args):
            a = args[i]
            if a in exact_flags:
                i += 1
                continue
            if (
                re.fullmatch(r"--tb=(?:short|long|line|no|auto|native)", a)
                or re.fullmatch(r"--maxfail=\d+", a)
                or re.fullmatch(r"--durations=\d+", a)
            ):
                i += 1
                continue
            if a in {"-k", "-m"}:
                if i + 1 >= len(args):
                    return f"Role confinement violation ({role}): incomplete 'pytest {a}'."
                i += 2
                continue
            if a.startswith("-"):
                return f"Role confinement violation ({role}): pytest flag '{a}' is not in the restricted-role allowlist."
            path_err = _check_workspace_non_swf_path(role, "pytest", a, base_cwd, allowed_roots)
            if path_err:
                return path_err
            i += 1
        return None

    if runner == "unittest":
        i = 0
        while i < len(args):
            a = args[i]
            if a in {"discover", "-v", "-q", "-f"}:
                i += 1
                continue
            if a == "-s":
                if i + 1 >= len(args):
                    return f"Role confinement violation ({role}): incomplete 'unittest -s'."
                path_err = _check_workspace_non_swf_path(role, "unittest", args[i + 1], base_cwd, allowed_roots)
                if path_err:
                    return path_err
                i += 2
                continue
            if a == "-p":
                if i + 1 >= len(args) or not re.fullmatch(r"test[A-Za-z0-9_*.-]*\.py", args[i + 1]):
                    return f"Role confinement violation ({role}): unittest '-p' pattern must match test*.py."
                i += 2
                continue
            if a.startswith("-"):
                return f"Role confinement violation ({role}): unittest flag '{a}' is not allowlisted."
            if "/" in a or a.endswith(".py"):
                path_err = _check_workspace_non_swf_path(role, "unittest", a, base_cwd, allowed_roots)
                if path_err:
                    return path_err
            elif not re.fullmatch(r"[A-Za-z0-9_.]+", a):
                return f"Role confinement violation ({role}): invalid unittest target '{a}'."
            i += 1
        return None

    if runner == "py_compile":
        if not args:
            return f"Role confinement violation ({role}): py_compile requires at least one .py file."
        for a in args:
            if a.startswith("-") or not a.endswith(".py"):
                return f"Role confinement violation ({role}): py_compile accepts only workspace .py files (got '{a}')."
            path_err = _check_workspace_non_swf_path(role, "py_compile", a, base_cwd, allowed_roots)
            if path_err:
                return path_err
        return None

    if runner == "vitest":
        i = 0
        while i < len(args):
            a = args[i]
            if a in {"run", "--passWithNoTests", "--no-color", "--bail"}:
                i += 1
                continue
            if re.fullmatch(r"--bail=\d+", a) or re.fullmatch(r"--reporter=(?:default|verbose|dot|basic)", a):
                i += 1
                continue
            if a == "-t":
                if i + 1 >= len(args):
                    return f"Role confinement violation ({role}): incomplete 'vitest -t'."
                i += 2
                continue
            if a.startswith("-"):
                return f"Role confinement violation ({role}): vitest flag '{a}' is not in the restricted-role allowlist."
            path_err = _check_workspace_non_swf_path(role, "vitest", a, base_cwd, allowed_roots)
            if path_err:
                return path_err
            i += 1
        return None

    if runner == "eslint":
        i = 0
        while i < len(args):
            a = args[i]
            if a in {"--quiet", "--no-error-on-unmatched-pattern"} or re.fullmatch(r"--max-warnings=\d+", a):
                i += 1
                continue
            if a == "--max-warnings":
                if i + 1 >= len(args) or not args[i + 1].isdigit():
                    return f"Role confinement violation ({role}): invalid 'eslint --max-warnings'."
                i += 2
                continue
            if a.startswith("-"):
                return f"Role confinement violation ({role}): eslint flag '{a}' is not in the restricted-role allowlist."
            path_err = _check_workspace_non_swf_path(role, "eslint", a, base_cwd, allowed_roots)
            if path_err:
                return path_err
            i += 1
        return None

    if runner == "tsc":
        has_no_emit = False
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--noEmit":
                has_no_emit = True
                i += 1
                continue
            if a in {"--pretty", "--pretty=true", "--pretty=false"}:
                i += 1
                continue
            proj_val: str | None = None
            if a in {"-p", "--project"}:
                if i + 1 >= len(args):
                    return f"Role confinement violation ({role}): incomplete 'tsc {a}' flag."
                proj_val = args[i + 1]
                i += 2
            elif a.startswith("--project="):
                proj_val = a.split("=", 1)[1]
                i += 1
            else:
                return f"Role confinement violation ({role}): tsc argument '{a}' is not in the restricted-role allowlist."
            resolved_proj = _resolve_path_candidate(proj_val, base_cwd)
            if (
                _check_path_allowed(resolved_proj, allowed_roots, proj_val) is not None
                or _is_inside_swf_dir(resolved_proj, allowed_roots)
                or not (resolved_proj.name.startswith("tsconfig") and resolved_proj.name.endswith(".json"))
            ):
                return (
                    f"Role confinement violation ({role}): 'tsc -p {proj_val}' is blocked; "
                    "project path must be a workspace tsconfig*.json outside '.swf/'."
                )
        if not has_no_emit:
            return f"Role confinement violation ({role}): 'npx tsc' requires '--noEmit' for restricted roles."
        return None

    return f"Role confinement violation ({role}): unknown runner '{runner}'."


def _check_restricted_role_shell(
    role: str,
    command: str,
    base_cwd: Path,
    allowed_roots: list[Path],
) -> str | None:
    """Enforce strict default-deny command allowlist and .swf/-only redirections for restricted roles."""
    # 1. Deny process substitutions <(...) and >(...).
    if _has_process_substitution(command):
        return (
            f"Role confinement violation ({role}): process substitution (<(...) / >(...)) "
            "is blocked for restricted roles."
        )

    # 2. Inspect every command segment (and its redirections relative to current_cwd) against the strict allowlist.
    current_cwd = base_cwd
    for seg in _split_shell_segments(command):
        for tgt in _extract_unquoted_redirection_targets(seg):
            if any(ch in tgt for ch in "$`*?[]"):
                return (
                    f"Role confinement violation ({role}): dynamic/glob redirection target '{tgt}' "
                    "is blocked for restricted roles."
                )
            if tgt == "/dev/null":
                continue
            resolved = _resolve_path_candidate(tgt, current_cwd)
            if not _is_inside_swf_dir(resolved, allowed_roots):
                return (
                    f"Role confinement violation ({role}): shell redirection to '{tgt}' "
                    "is blocked; writes are restricted to '.swf/'."
                )

        seg_no_redir = _strip_unquoted_redirections(seg)
        tokens, parse_ok = _tokenize_segment(seg_no_redir)
        if not parse_ok:
            return (
                f"Role confinement violation ({role}): unparseable shell quoting in segment "
                "cannot be verified against the restricted-role allowlist."
            )
        if not tokens:
            continue

        # Allow only strictly allowlisted leading env assignments; deny standalone assignment segments.
        idx = 0
        while idx < len(tokens) and ENV_ASSIGN_RE.match(tokens[idx]):
            env_err = _check_restricted_env_assignment(role, tokens[idx])
            if env_err:
                return env_err
            idx += 1

        if idx > 0 and idx >= len(tokens):
            return (
                f"Role confinement violation ({role}): standalone variable assignment without a command "
                "is blocked for restricted roles."
            )

        tokens = tokens[idx:]
        if not tokens:
            continue

        raw_exe = tokens[0]
        exe = Path(raw_exe).name
        rest = tokens[1:]

        # Safe workspace directory change (`cd <workspace-non-swf-dir>`) updates current_cwd for chained commands.
        if raw_exe == "cd":
            if len(rest) != 1 or rest[0].startswith("-"):
                return f"Role confinement violation ({role}): 'cd' requires exactly one workspace directory path."
            cd_err = _check_workspace_non_swf_path(role, "cd", rest[0], current_cwd, allowed_roots)
            if cd_err:
                return cd_err
            current_cwd = _resolve_path_candidate(rest[0], current_cwd)
            continue

        # Never execute any binary or script inside .swf/.
        if ".swf" in Path(raw_exe).parts:
            return (
                f"Role confinement violation ({role}): executing '{raw_exe}' inside '.swf/' is blocked."
            )

        # Category A: Explicit read-only utilities with strict per-command flag allowlists.
        if _is_safe_bare_or_system_exe(raw_exe, exe) and exe in RESTRICTED_READONLY_UTILS:
            util_err = _check_restricted_readonly_util(role, exe, rest, current_cwd, allowed_roots)
            if util_err:
                return util_err
            continue

        # Category B: Read-only git subcommands only.
        if _is_safe_bare_or_system_exe(raw_exe, "git"):
            git_err = _check_restricted_git(role, tokens, current_cwd, allowed_roots)
            if git_err:
                return git_err
            continue

        # Category C: Read-only gh subcommands only.
        if _is_safe_bare_or_system_exe(raw_exe, "gh"):
            gh_err = _check_restricted_gh(role, tokens)
            if gh_err:
                return gh_err
            continue

        # Category D (direct): scripts/swf_ctl.py invoked directly.
        if exe == "swf_ctl.py":
            ctl_err = _validate_swf_ctl_invocation(role, raw_exe, rest, current_cwd, allowed_roots)
            if ctl_err:
                return ctl_err
            continue

        # Category D & E (python): ONLY scripts/swf_ctl.py or -m {pytest, unittest, py_compile}.
        if _is_python_exe(raw_exe):
            p_idx = 0
            while p_idx < len(rest) and rest[p_idx] in {"-u", "-B", "-s", "-E"}:
                p_idx += 1
            if p_idx >= len(rest):
                return f"Role confinement violation ({role}): bare interactive '{exe}' is blocked."
            head = rest[p_idx]
            if head == "-m":
                if p_idx + 1 >= len(rest):
                    return f"Role confinement violation ({role}): missing module after '{exe} -m'."
                mod_name = rest[p_idx + 1]
                mod_args = rest[p_idx + 2 :]
                if mod_name not in RESTRICTED_PYTHON_MODULES:
                    return (
                        f"Role confinement violation ({role}): '{exe} -m {mod_name}' is blocked; "
                        f"only -m ({', '.join(sorted(RESTRICTED_PYTHON_MODULES))}) are permitted."
                    )
                runner_err = _check_restricted_runner_args(role, mod_name, mod_args, current_cwd, allowed_roots)
                if runner_err:
                    return runner_err
                continue
            if head.startswith("-"):
                return (
                    f"Role confinement violation ({role}): '{exe} {head}' is blocked; "
                    "inline execution and unapproved interpreter flags are not permitted."
                )
            # Only workspace scripts/swf_ctl.py may be executed as a python script.
            ctl_err = _validate_swf_ctl_invocation(role, head, rest[p_idx + 1 :], current_cwd, allowed_roots)
            if ctl_err:
                return ctl_err
            continue

        # Category E: pytest / vitest binaries.
        if exe == "pytest" and (raw_exe == "pytest" or raw_exe.replace("\\", "/").endswith(("/.venv/bin/pytest", "/venv/bin/pytest", "/bin/pytest"))):
            runner_err = _check_restricted_runner_args(role, "pytest", rest, current_cwd, allowed_roots)
            if runner_err:
                return runner_err
            continue
        if exe == "vitest" and (raw_exe == "vitest" or raw_exe.replace("\\", "/").endswith(("node_modules/.bin/vitest", "/bin/vitest"))):
            runner_err = _check_restricted_runner_args(role, "vitest", rest, current_cwd, allowed_roots)
            if runner_err:
                return runner_err
            continue
        if exe == "eslint" and (raw_exe == "eslint" or raw_exe.replace("\\", "/").endswith(("node_modules/.bin/eslint", "/bin/eslint"))):
            runner_err = _check_restricted_runner_args(role, "eslint", rest, current_cwd, allowed_roots)
            if runner_err:
                return runner_err
            continue
        if exe == "tsc" and (raw_exe == "tsc" or raw_exe.replace("\\", "/").endswith(("node_modules/.bin/tsc", "/bin/tsc"))):
            runner_err = _check_restricted_runner_args(role, "tsc", rest, current_cwd, allowed_roots)
            if runner_err:
                return runner_err
            continue

        # Category E: npm test / npm run <allowlisted script> with optional --prefix/-C <dir> or --workspace <pkg>, ZERO forwarded `--` args.
        if _is_safe_bare_or_system_exe(raw_exe, "npm"):
            npm_tokens = list(rest)
            if "--" in npm_tokens:
                return f"Role confinement violation ({role}): 'npm' extra argument forwarding ('--') is blocked."
            cleaned_npm: list[str] = []
            n_idx = 0
            while n_idx < len(npm_tokens):
                nt = npm_tokens[n_idx]
                if nt in {"--prefix", "-C"}:
                    if n_idx + 1 >= len(npm_tokens):
                        return f"Role confinement violation ({role}): missing directory after 'npm {nt}'."
                    p_err = _check_workspace_non_swf_path(role, "npm", npm_tokens[n_idx + 1], current_cwd, allowed_roots)
                    if p_err:
                        return p_err
                    n_idx += 2
                    continue
                if nt in {"--workspace", "-w"}:
                    if n_idx + 1 >= len(npm_tokens) or not re.fullmatch(r"@[A-Za-z0-9._-]+/[A-Za-z0-9._-]+|[A-Za-z0-9._-]+", npm_tokens[n_idx + 1]):
                        return f"Role confinement violation ({role}): invalid package name after 'npm {nt}'."
                    n_idx += 2
                    continue
                cleaned_npm.append(nt)
                n_idx += 1
            if len(cleaned_npm) == 1 and cleaned_npm[0] in {"test", "t"}:
                continue
            if len(cleaned_npm) == 2 and cleaned_npm[0] == "run" and cleaned_npm[1] in RESTRICTED_NPM_RUN_SCRIPTS:
                continue
            return (
                f"Role confinement violation ({role}): 'npm {' '.join(rest)}' is blocked; "
                f"only exact 'npm test' and 'npm run <{'|'.join(sorted(RESTRICTED_NPM_RUN_SCRIPTS))}>' "
                "(with optional --prefix/-C or --workspace and no extra arguments) are permitted."
            )

        # Category E: npx vitest / npx tsc --noEmit / npx eslint (no --fix or custom config/plugins).
        if _is_safe_bare_or_system_exe(raw_exe, "npx"):
            npx_idx = 0
            while npx_idx < len(rest) and rest[npx_idx] in {"--no", "--no-install"}:
                npx_idx += 1
            if npx_idx >= len(rest):
                return f"Role confinement violation ({role}): bare 'npx' is blocked."
            npx_tool = rest[npx_idx]
            npx_args = rest[npx_idx + 1 :]
            if npx_tool in {"vitest", "tsc", "eslint"}:
                runner_err = _check_restricted_runner_args(role, npx_tool, npx_args, current_cwd, allowed_roots)
                if runner_err:
                    return runner_err
                continue
            return (
                f"Role confinement violation ({role}): 'npx {npx_tool}' is blocked; "
                "only 'vitest', 'tsc --noEmit', and read-only 'eslint' are permitted."
            )

        # Default deny for all other commands (bash, sh, find, dd, awk, sed, curl, wget, node, perl, ruby, etc.).
        return (
            f"Role confinement violation ({role}): command '{raw_exe}' is not in the restricted-role allowlist; "
            "only read-only inspection, test/lint runners, and role-scoped swf_ctl.py commands are permitted."
        )

    return None


def _is_write_tool(tool_name: str, has_content: bool) -> bool:
    if tool_name.lower() in WRITE_TOOLS:
        return True
    return has_content


def _is_shell_tool(tool_name: str, commands: list[str]) -> bool:
    if SHELL_TOOL_RE.search(tool_name):
        return True
    return bool(commands)


def _handle_pre_tool_use() -> int:
    raw_text, read_err = _read_stdin_bounded()
    if read_err:
        return _deny(read_err)

    payload, parse_err = _parse_event(raw_text or "")
    if parse_err or payload is None:
        return _deny(parse_err or "fail-closed: invalid hook event")

    tool_name, name_err = _extract_tool_name(payload)
    if name_err or tool_name is None:
        return _deny(name_err or "fail-closed: invalid toolName")

    tool_args, args_err = _extract_tool_args(payload)
    if args_err or tool_args is None:
        return _deny(args_err or "fail-closed: invalid toolArgs")

    event_cwd, cwd_err = _resolve_event_cwd(payload)
    if cwd_err:
        return _deny(cwd_err)

    bundle_root = get_bundle_root()
    allowed_roots = get_allowed_roots(event_cwd, bundle_root)
    base_cwd = event_cwd if event_cwd is not None else Path.cwd().resolve()

    tool_is_shell_by_name = bool(SHELL_TOOL_RE.search(tool_name))
    paths, contents, commands, patches, walk_err = _collect_args(
        tool_args, is_shell_tool=tool_is_shell_by_name
    )
    if walk_err:
        return _deny(walk_err)

    role = _normalize_role(payload)
    is_apply_patch = tool_name.lower() == "apply_patch" or any(_looks_like_apply_patch(p) for p in patches)

    # 0. apply_patch / patch payload validation (paths, role confinement, secrets, authorship).
    if is_apply_patch:
        patch_texts = list(patches)
        if not patch_texts and tool_name.lower() == "apply_patch":
            # Also accept patch text delivered under content keys for apply_patch calls.
            patch_texts = [c for c in contents if c.strip()]
        if not patch_texts:
            return _deny("fail-closed: apply_patch call missing patch payload")
        for patch_text in patch_texts:
            ops, patch_err = _parse_apply_patch(patch_text)
            if patch_err:
                return _deny(patch_err)
            for raw_target, added_text in ops:
                if not os.path.isabs(os.path.expanduser(raw_target)) and event_cwd is not None:
                    cwd_check = _check_path_allowed(event_cwd, allowed_roots, str(event_cwd))
                    if cwd_check:
                        return _deny(cwd_check)
                resolved_target = _resolve_path_candidate(raw_target, base_cwd)
                path_err = _check_path_allowed(resolved_target, allowed_roots, raw_target)
                if path_err:
                    return _deny(path_err)
                if role in RESTRICTED_ROLES and not _is_inside_swf_dir(resolved_target, allowed_roots):
                    return _deny(
                        f"Role confinement violation ({role}): apply_patch cannot modify '{resolved_target}'. "
                        f"Role '{role}' may only write inside '.swf/'."
                    )
                if added_text:
                    if resolved_target.name != ".env":
                        secret_hits = _scan_secrets(added_text)
                        if secret_hits:
                            return _deny(
                                "Secret scan violation: blocked apply_patch containing likely secret(s): "
                                + ", ".join(sorted(set(secret_hits)))
                                + "."
                            )
                    auth_hits = _scan_authorship(added_text)
                    if auth_hits:
                        return _deny(
                            "Authorship policy violation: blocked apply_patch containing forbidden attribution: "
                            + ", ".join(sorted(set(auth_hits)))
                            + "."
                        )

    # 1. Workspace boundary check on all path arguments.
    resolved_paths: list[Path] = []
    for raw_p in paths:
        if not raw_p or not raw_p.strip():
            continue
        # If resolving a relative path, ensure event_cwd itself is not forbidden/outside workspace.
        if not os.path.isabs(os.path.expanduser(raw_p)) and event_cwd is not None:
            cwd_check = _check_path_allowed(event_cwd, allowed_roots, str(event_cwd))
            if cwd_check:
                return _deny(cwd_check)
        resolved = _resolve_path_candidate(raw_p, base_cwd)
        path_err = _check_path_allowed(resolved, allowed_roots, raw_p)
        if path_err:
            return _deny(path_err)
        resolved_paths.append(resolved)

    is_write = _is_write_tool(tool_name, bool(contents)) and not is_apply_patch
    is_shell = _is_shell_tool(tool_name, commands)

    # 2. Subagent role write confinement on file write/edit tools.
    if role in RESTRICTED_ROLES and is_write:
        if not resolved_paths:
            return _deny(
                f"Role confinement violation ({role}): write tool '{tool_name}' requires an explicit path inside '.swf/'."
            )
        for resolved in resolved_paths:
            if not _is_inside_swf_dir(resolved, allowed_roots):
                return _deny(
                    f"Role confinement violation ({role}): cannot write to '{resolved}'. "
                    f"Role '{role}' may only write inside '.swf/'."
                )

    # 3. Secret & authorship footprint scan on written content (including arbitrary write-tool patch/input strings).
    write_strings = list(contents)
    if is_write and patches:
        write_strings.extend(patches)
    if is_write and write_strings:
        combined_content = "\n".join(write_strings)
        # Skip secret scan ONLY if every target path has basename exactly ".env".
        skip_secrets = bool(resolved_paths) and all(p.name == ".env" for p in resolved_paths)
        if not skip_secrets:
            secret_hits = _scan_secrets(combined_content)
            if secret_hits:
                return _deny(
                    "Secret scan violation: blocked write containing likely secret(s): "
                    + ", ".join(sorted(set(secret_hits)))
                    + "."
                )
        auth_hits = _scan_authorship(combined_content)
        if auth_hits:
            return _deny(
                "Authorship policy violation: blocked write containing forbidden attribution: "
                + ", ".join(sorted(set(auth_hits)))
                + "."
            )

    # 4. Shell command checks across top-level + recursively expanded inner commands.
    if is_shell:
        for raw_cmd in commands:
            if not raw_cmd or not raw_cmd.strip():
                continue
            expanded_cmds, exp_err = _expand_shell_commands(raw_cmd)
            if exp_err:
                return _deny(exp_err)

            for cmd in expanded_cmds:
                danger_err = _check_dangerous_commands(cmd, base_cwd, allowed_roots)
                if danger_err:
                    return _deny(danger_err)

                if role in RESTRICTED_ROLES:
                    role_shell_err = _check_restricted_role_shell(role, cmd, base_cwd, allowed_roots)
                    if role_shell_err:
                        return _deny(role_shell_err)

                branch_err = _check_git_push_and_branch(cmd, base_cwd)
                if branch_err:
                    return _deny(branch_err)

                merge_err = _check_pr_merge_gate(cmd, event_cwd, bundle_root)
                if merge_err:
                    return _deny(merge_err)

            for cmd in expanded_cmds:
                dyn_err = _check_dynamic_command_word(cmd)
                if dyn_err:
                    return _deny(dyn_err)

    return _allow()


def _resolve_audit_log_dir(event_cwd: Path | None, bundle_root: Path) -> Path:
    env_dir = os.environ.get("SWF_AUDIT_LOG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()

    target = _read_current_target(bundle_root)
    if target is not None:
        target_swf = Path(target["repo_root"]).resolve() / ".swf"
        if target_swf.is_dir():
            return target_swf / "logs"

    if event_cwd is not None and (event_cwd / ".swf").is_dir():
        return event_cwd / ".swf" / "logs"

    return bundle_root / ".swf" / "logs"


def _handle_post_tool_use() -> int:
    try:
        raw_text, _ = _read_stdin_bounded()
        payload, _ = _parse_event(raw_text or "")
        if payload is None:
            return _emit_json({})

        bundle_root = get_bundle_root()
        event_cwd, _ = _resolve_event_cwd(payload)
        log_dir = _resolve_audit_log_dir(event_cwd, bundle_root)

        # Never write audit logs inside forbidden system directories like /tmp.
        if any(_is_under(log_dir, f) for f in _forbidden_roots()):
            return _emit_json({})

        session_id = payload.get("sessionId") or payload.get("session_id") or ""
        tool_name = payload.get("toolName") or payload.get("tool_name") or ""
        agent_type = _normalize_role(payload)

        raw_args = payload.get("toolArgs") if "toolArgs" in payload else payload.get("tool_input")
        decoded_args, _ = _decode_single_args(raw_args)
        arg_keys = sorted(_redact_secrets(str(k)) for k in decoded_args.keys()) if isinstance(decoded_args, dict) else []

        record = {
            "ts": utc_now(),
            "sessionId": _redact_secrets(str(session_id)),
            "agentType": _redact_secrets(str(agent_type)),
            "toolName": _redact_secrets(str(tool_name)),
            "argKeys": arg_keys,
        }

        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "tool-audit.jsonl"
        with open(log_file, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
    except Exception:
        pass
    return _emit_json({})


def _handle_session_start() -> int:
    try:
        raw_text, _ = _read_stdin_bounded()
        payload, _ = _parse_event(raw_text or "")
        event_cwd = None
        if isinstance(payload, dict):
            event_cwd, _ = _resolve_event_cwd(payload)

        bundle_root = get_bundle_root()
        _state_path, state = _locate_active_state(event_cwd, bundle_root)
        if not isinstance(state, dict):
            return 0

        pr = state.get("pr") if isinstance(state.get("pr"), dict) else {}
        if pr.get("merged") is True or state.get("status") == "completed":
            return 0

        run_id = str(state.get("run_id", "unknown"))
        issue_ref = str(state.get("issue_ref", ""))
        branch = str(state.get("branch", ""))
        status = str(state.get("status", "unknown"))
        milestones = state.get("milestones") if isinstance(state.get("milestones"), list) else []
        total_m = len(milestones)
        done_m = sum(1 for m in milestones if isinstance(m, dict) and m.get("phase") == "done")
        active_m = next((m for m in milestones if isinstance(m, dict) and m.get("phase") != "done"), None)

        if active_m is not None:
            progress = f"M{active_m.get('id', '?')} ({active_m.get('phase', 'unknown')}) [{done_m}/{total_m} done]"
        elif total_m > 0:
            progress = f"all {total_m} milestones done (ready for Stage 4 PR)"
        else:
            progress = "awaiting validated playbook"

        banner = (
            f"Active SWF Run: {run_id} | Issue: {issue_ref} | Branch: {branch} | "
            f"Status: {status} | Progress: {progress}. "
            "Run `python3 scripts/swf_ctl.py next-action --json` to continue."
        )
        if len(banner) > MAX_BANNER_CHARS:
            banner = banner[: MAX_BANNER_CHARS - 3] + "..."
        sys.stdout.write(banner + "\n")
        sys.stdout.flush()
    except Exception:
        pass
    return 0


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if "--post" in args:
        return _handle_post_tool_use()
    if "--session-start" in args:
        return _handle_session_start()

    try:
        return _handle_pre_tool_use()
    except Exception:
        return _deny("SWF hook internal error: fail-closed")


if __name__ == "__main__":
    raise SystemExit(main())
