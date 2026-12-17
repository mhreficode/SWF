#!/usr/bin/env python3
"""Install and verify the portable SWF bundle inside any target repository.

Copies SWF skills, agents, hooks, and control/PR scripts into `--target <repo>`
while preserving all existing non-SWF files under `.github/`, updates
`<target>/.gitignore` with `.swf/`, and optionally runs `--verify`.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

SWF_SOURCE_DEFAULT = Path(__file__).resolve().parent.parent

REQUIRED_AGENTS = (
    "swf-orchestrator.agent.md",
    "swf-planner.agent.md",
    "swf-executor.agent.md",
    "swf-reviewer.agent.md",
    "swf-tester.agent.md",
    "swf-release.agent.md",
)

EXECUTABLE_REL_PATHS = (
    Path("hooks/swf_hook.py"),
    Path("scripts/swf_ctl.py"),
    Path("scripts/swf_pr.py"),
)

SINGLE_FILE_MAPPINGS = (
    (Path(".github/hooks/swf-guards.json"), False),
    (Path("hooks/swf_hook.py"), True),
    (Path("scripts/swf_ctl.py"), True),
    (Path("scripts/swf_pr.py"), True),
)


def _reject_tmp(path: Path, label: str) -> None:
    resolved = path.resolve()
    if resolved == Path("/tmp") or resolved.is_relative_to(Path("/tmp")):
        raise ValueError(f"{label} must not be inside /tmp: {resolved}")


def _make_executable(path: Path) -> None:
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _copy_file(src: Path, dst: Path, *, executable: bool = False, dry_run: bool = False) -> None:
    if not src.is_file():
        raise FileNotFoundError(f"Source file missing: {src}")
    if dry_run:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if executable:
        _make_executable(dst)


def _ensure_gitignore_entry(target: Path, *, dry_run: bool = False) -> bool:
    """Ensure `.swf/` is listed in `<target>/.gitignore`. Returns True if modified."""
    gitignore = target / ".gitignore"
    existing_lines: list[str] = []
    if gitignore.is_file():
        existing_text = gitignore.read_text(encoding="utf-8")
        existing_lines = existing_text.splitlines()
        for line in existing_lines:
            stripped = line.strip()
            if stripped in {".swf/", ".swf", "/.swf/", "/.swf"}:
                return False
    else:
        existing_text = ""

    if dry_run:
        return True

    prefix = existing_text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if prefix:
        prefix += "\n"
    updated = prefix + "# Software Factory (SWF) runtime artifacts\n.swf/\n"
    gitignore.write_text(updated, encoding="utf-8")
    return True


def install_swf(
    source: Path,
    target: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    source = source.resolve()
    target = target.resolve()
    _reject_tmp(source, "--source")
    _reject_tmp(target, "--target")

    if not source.is_dir():
        raise FileNotFoundError(f"SWF source directory does not exist: {source}")
    if not target.is_dir():
        raise FileNotFoundError(f"Target repository directory does not exist: {target}")
    if source == target:
        raise ValueError("Refusing to install SWF onto itself (--source == --target).")

    copied: list[str] = []

    # 1. Sync .github/skills/swf/ recursively (never touching other skills).
    src_skill_dir = source / ".github" / "skills" / "swf"
    if not src_skill_dir.is_dir():
        raise FileNotFoundError(f"Source skill directory missing: {src_skill_dir}")
    for src_file in sorted(src_skill_dir.rglob("*")):
        if src_file.is_file():
            rel = src_file.relative_to(source)
            _copy_file(src_file, target / rel, executable=False, dry_run=dry_run)
            copied.append(str(rel))

    # 2. Sync .github/agents/swf-*.agent.md (preserving existing non-SWF agents).
    src_agents_dir = source / ".github" / "agents"
    if not src_agents_dir.is_dir():
        raise FileNotFoundError(f"Source agents directory missing: {src_agents_dir}")
    for src_agent in sorted(src_agents_dir.glob("swf-*.agent.md")):
        if src_agent.is_file():
            rel = src_agent.relative_to(source)
            _copy_file(src_agent, target / rel, executable=False, dry_run=dry_run)
            copied.append(str(rel))

    # 3. Sync hook config + Python scripts (preserving existing non-SWF hooks/scripts).
    for rel_path, is_exec in SINGLE_FILE_MAPPINGS:
        _copy_file(source / rel_path, target / rel_path, executable=is_exec, dry_run=dry_run)
        copied.append(str(rel_path))

    # 4. Update .gitignore with .swf/.
    gitignore_updated = _ensure_gitignore_entry(target, dry_run=dry_run)

    return {
        "ok": True,
        "source": str(source),
        "target": str(target),
        "dry_run": dry_run,
        "copied_count": len(copied),
        "copied_files": copied,
        "gitignore_updated": gitignore_updated,
    }


def verify_swf(target: Path) -> dict[str, Any]:
    target = target.resolve()
    errors: list[str] = []

    expected_files = [
        Path(".github/skills/swf/SKILL.md"),
        Path(".github/skills/swf/templates/PLAYBOOK.template.md"),
        Path(".github/skills/swf/references/lifecycle-protocol.md"),
        Path(".github/hooks/swf-guards.json"),
        Path("hooks/swf_hook.py"),
        Path("scripts/swf_ctl.py"),
        Path("scripts/swf_pr.py"),
        *[Path(".github/agents") / name for name in REQUIRED_AGENTS],
    ]

    for rel in expected_files:
        full = target / rel
        if not full.is_file() or full.stat().st_size == 0:
            errors.append(f"Missing or empty installed file: {rel}")

    for rel in EXECUTABLE_REL_PATHS:
        full = target / rel
        if full.is_file():
            if not os.access(full, os.X_OK):
                errors.append(f"Installed script is not executable: {rel}")
            try:
                ast.parse(full.read_text(encoding="utf-8"), filename=str(full))
            except SyntaxError as exc:
                errors.append(f"Syntax error in {rel}: {exc}")

    hook_json = target / ".github" / "hooks" / "swf-guards.json"
    if hook_json.is_file():
        try:
            data = json.loads(hook_json.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "hooks" not in data:
                errors.append("Invalid .github/hooks/swf-guards.json: missing 'hooks' key")
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"Failed to parse .github/hooks/swf-guards.json: {exc}")

    gitignore = target / ".gitignore"
    if not gitignore.is_file():
        errors.append("Missing .gitignore with .swf/ entry")
    else:
        lines = [ln.strip() for ln in gitignore.read_text(encoding="utf-8").splitlines()]
        if not any(ln in {".swf/", ".swf", "/.swf/", "/.swf"} for ln in lines):
            errors.append(".gitignore does not ignore .swf/")

    return {
        "verified": len(errors) == 0,
        "target": str(target),
        "checked_files": len(expected_files),
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install_swf.py",
        description="Install and verify the SWF bundle in a target repository.",
    )
    parser.add_argument("--target", required=True, help="Target repository directory")
    parser.add_argument(
        "--source",
        default=str(SWF_SOURCE_DEFAULT),
        help="SWF bundle source directory (default: parent of scripts/)",
    )
    parser.add_argument("--verify", action="store_true", help="Verify installation after syncing")
    parser.add_argument("--verify-only", action="store_true", help="Verify an existing installation without copying")
    parser.add_argument("--dry-run", action="store_true", help="Preview files to copy without modifying target")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    source = Path(args.source).expanduser()
    target = Path(args.target).expanduser()

    try:
        result: dict[str, Any] = {}
        if not args.verify_only:
            result["install"] = install_swf(source, target, dry_run=bool(args.dry_run))
        if args.verify or args.verify_only:
            verification = verify_swf(target)
            result["verify"] = verification
            ok = verification["verified"]
        else:
            ok = True
        result["ok"] = ok
    except (OSError, ValueError) as exc:
        err = {"ok": False, "error": str(exc)}
        if args.as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result, indent=2))
    else:
        if "install" in result:
            inst = result["install"]
            mode = "DRY-RUN" if inst["dry_run"] else "INSTALLED"
            print(
                f"{mode}: synced {inst['copied_count']} SWF files to {inst['target']} "
                f"(gitignore_updated={inst['gitignore_updated']})"
            )
        if "verify" in result:
            ver = result["verify"]
            if ver["verified"]:
                print(f"VERIFIED: {ver['checked_files']} SWF files + .gitignore OK in {ver['target']}")
            else:
                print("VERIFY FAILED:\n" + "\n".join(f"  - {e}" for e in ver["errors"]), file=sys.stderr)

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
