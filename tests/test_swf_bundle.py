"""Bundle integrity, frontmatter, config, launcher, and installer tests for SWF."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

SWF_ROOT = Path(__file__).resolve().parent.parent
SCRATCH_ROOT = SWF_ROOT / ".scratch"
PYTHON_BIN = sys.executable

ALLOWED_AGENT_FRONTMATTER_KEYS = {"name", "description", "tools", "model", "reasoning-effort"}
VERIFIED_COPILOT_TOOLS = {
    "view",
    "glob",
    "grep",
    "create",
    "edit",
    "bash",
    "read_bash",
    "stop_bash",
    "list_bash",
    "web_fetch",
    "web_search",
    "task",
    "skill",
    "sql",
}

EXPECTED_AGENTS: dict[str, dict[str, Any]] = {
    "swf-orchestrator.agent.md": {
        "name": "swf-orchestrator",
        "model": ["claude-sonnet-5.5", "claude-opus-5.5"],
        "reasoning-effort": "high",
        "has_tools": False,
    },
    "swf-planner.agent.md": {
        "name": "swf-planner",
        "model": ["claude-opus-5.5", "gemini-4-carbon"],
        "reasoning-effort": "high",
        "has_tools": True,
    },
    "swf-executor.agent.md": {
        "name": "swf-executor",
        "model": ["claude-sonnet-5.5", "gemini-4-neon"],
        "reasoning-effort": "high",
        "has_tools": False,
    },
    "swf-reviewer.agent.md": {
        "name": "swf-reviewer",
        "model": "claude-haiku-5.5",
        "reasoning-effort": None,
        "has_tools": True,
    },
    "swf-tester.agent.md": {
        "name": "swf-tester",
        "model": "claude-haiku-5.5",
        "reasoning-effort": None,
        "has_tools": True,
    },
    "swf-release.agent.md": {
        "name": "swf-release",
        "model": ["claude-sonnet-5.5", "claude-haiku-5.5"],
        "reasoning-effort": None,
        "has_tools": True,
    },
}


def _parse_simple_yaml_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    """Minimal stdlib parser for YAML frontmatter (scalars, inline lists, block lists)."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines and lines[0].strip() == "---", f"{path} must start with '---'"
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    assert end_idx is not None, f"{path} frontmatter missing closing '---'"

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :])
    data: dict[str, Any] = {}
    current_list_key: str | None = None

    for raw in fm_lines:
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        if raw.startswith((" ", "\t")) and raw.strip().startswith("- "):
            assert current_list_key is not None, f"Unexpected list item in {path}: {raw}"
            item = raw.strip()[2:].strip().strip('"').strip("'")
            data[current_list_key].append(item)
            continue

        current_list_key = None
        assert ":" in raw, f"Invalid frontmatter line in {path}: {raw}"
        key, raw_val = raw.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if not val:
            data[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            data[key] = [p.strip().strip('"').strip("'") for p in inner.split(",") if p.strip()]
        else:
            data[key] = val.strip('"').strip("'")

    return data, body


@pytest.fixture()
def scratch_repo() -> Path:
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    path = SCRATCH_ROOT / f"test_swf_install_{uuid.uuid4().hex[:10]}"
    path.mkdir(parents=True, exist_ok=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def test_skill_md_frontmatter_and_lifecycle_steps() -> None:
    skill_path = SWF_ROOT / ".github" / "skills" / "swf" / "SKILL.md"
    assert skill_path.is_file()
    fm, body = _parse_simple_yaml_frontmatter(skill_path)

    assert fm["name"] == "swf"
    assert "Software Factory" in fm["description"]
    assert "argument-hint" in fm and "--live" in fm["argument-hint"]

    for expected_phrase in (
        "Step 0",
        "Step 1",
        "Step 2",
        "Step 3",
        "Step 4",
        "Same-Executor Fast Fix Rule",
        "write_agent",
        "reuse_executor_agent_id",
        "requires_review_after_fix",
        "swf_ctl.py",
        "swf_pr.py",
        "copilot-pull-request-reviewer[bot]",
    ):
        assert expected_phrase in body, f"Missing expected phrase in SKILL.md: {expected_phrase}"


def test_playbook_template_validates_standalone() -> None:
    template_path = SWF_ROOT / ".github" / "skills" / "swf" / "templates" / "PLAYBOOK.template.md"
    assert template_path.is_file()
    proc = subprocess.run(
        [
            PYTHON_BIN,
            str(SWF_ROOT / "scripts" / "swf_ctl.py"),
            "validate-playbook",
            "--standalone",
            "--playbook",
            str(template_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(proc.stdout)
    assert report["valid"] is True
    assert report["milestone_count"] >= 2
    assert report["errors"] == []


def test_lifecycle_protocol_reference() -> None:
    ref_path = SWF_ROOT / ".github" / "skills" / "swf" / "references" / "lifecycle-protocol.md"
    assert ref_path.is_file()
    text = ref_path.read_text(encoding="utf-8")
    for token in ("10", "ACTIONABLE_REVIEW_COMMENTS", "reuse_executor_agent_id", "150,000", "200,000", "approved_sha"):
        assert token in text


def test_all_six_agents_frontmatter_and_tools() -> None:
    agents_dir = SWF_ROOT / ".github" / "agents"
    found = sorted(p.name for p in agents_dir.glob("swf-*.agent.md"))
    assert found == sorted(EXPECTED_AGENTS.keys())

    for filename, spec in EXPECTED_AGENTS.items():
        path = agents_dir / filename
        fm, body = _parse_simple_yaml_frontmatter(path)

        # Only verified Copilot CLI 1.0.122 frontmatter keys.
        unknown_keys = set(fm.keys()) - ALLOWED_AGENT_FRONTMATTER_KEYS
        assert not unknown_keys, f"{filename} has unverified frontmatter keys: {unknown_keys}"

        assert fm["name"] == spec["name"]
        assert isinstance(fm.get("description"), str) and len(fm["description"]) >= 20
        assert fm["model"] == spec["model"]

        if spec["reasoning-effort"] is not None:
            assert fm.get("reasoning-effort") == spec["reasoning-effort"]
        else:
            assert "reasoning-effort" not in fm

        if spec["has_tools"]:
            assert isinstance(fm.get("tools"), list) and len(fm["tools"]) > 0
            invalid_tools = set(fm["tools"]) - VERIFIED_COPILOT_TOOLS
            assert not invalid_tools, f"{filename} lists unverified tools: {invalid_tools}"
        else:
            assert "tools" not in fm, f"{filename} should omit tools to allow all tools"

        assert len(body.strip()) >= 100


def test_json_configs_and_plugin_manifest() -> None:
    copilot_settings_raw = (SWF_ROOT / ".github" / "copilot" / "settings.json").read_text(encoding="utf-8")
    copilot_settings = json.loads(copilot_settings_raw)
    assert copilot_settings["disableAllHooks"] is False
    assert copilot_settings["includeCoAuthoredBy"] is False
    assert "hooks" not in copilot_settings
    assert "COPILOT_PROJECT_DIR" not in copilot_settings_raw

    vscode_settings = json.loads((SWF_ROOT / ".vscode" / "settings.json").read_text(encoding="utf-8"))
    assert vscode_settings["chat.useAgentSkills"] is True
    assert vscode_settings["chat.hooks.enabled"] is True
    assert vscode_settings["chat.hooks.showWarnings"] is True

    mcp_raw = (SWF_ROOT / ".copilot" / "mcp-config.json").read_text(encoding="utf-8")
    mcp_cfg = json.loads(mcp_raw)
    assert mcp_cfg == {"mcpServers": {}}
    assert not re.search(r"(ghp_|github_pat_|sk-|token)", mcp_raw, re.IGNORECASE)

    plugin = json.loads((SWF_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "swf"
    assert (SWF_ROOT / plugin["skills"]).is_dir()
    assert (SWF_ROOT / plugin["agents"]).is_dir()
    assert (SWF_ROOT / plugin["hooks"]).is_file()

    copilot_instr = (SWF_ROOT / ".github" / "copilot-instructions.md").read_text(encoding="utf-8")
    agents_guide = (SWF_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert len(copilot_instr) > 500
    assert len(agents_guide) > 1500
    for required in ("AGENTS.md", "PROJECT_KNOWLEDGE.md", "swf_ctl.py status", "write_agent"):
        assert required in copilot_instr
    for required in (
        "Fast Catch-Up Protocol",
        "Who to Work With",
        "How to Work With SWF",
        "swf-orchestrator",
        "swf-planner",
        "swf-executor",
        "swf-reviewer",
        "swf-tester",
        "swf-release",
        "DISABLED_NO_PUSH",
    ):
        assert required in agents_guide


def test_swf_copilot_launcher_check() -> None:
    launcher = SWF_ROOT / "bin" / "swf_copilot.sh"
    assert launcher.is_file()
    assert os.access(launcher, os.X_OK)
    proc = subprocess.run([str(launcher), "--check"], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "[SWF Check] OK" in proc.stdout

    # Unsafe --target-repo must be refused in both --check and launch modes.
    for args in (["--check", "--target-repo", "/usr"], ["--target-repo", "/usr"]):
        bad = subprocess.run([str(launcher), *args], capture_output=True, text=True, check=False)
        assert bad.returncode != 0
        assert "Refusing unsafe --target-repo" in bad.stderr


def test_install_swf_preserves_existing_files_and_verifies(scratch_repo: Path) -> None:
    # Seed non-SWF files in target repo to verify preservation.
    (scratch_repo / ".github" / "agents").mkdir(parents=True)
    (scratch_repo / ".github" / "skills" / "custom-skill").mkdir(parents=True)
    (scratch_repo / ".github" / "hooks").mkdir(parents=True)

    existing_agent = scratch_repo / ".github" / "agents" / "existing-domain.agent.md"
    existing_skill = scratch_repo / ".github" / "skills" / "custom-skill" / "SKILL.md"
    existing_hook = scratch_repo / ".github" / "hooks" / "existing-hook.json"
    gitignore = scratch_repo / ".gitignore"

    existing_agent.write_text("---\nname: existing-domain\ndescription: keep me\n---\nBody\n", encoding="utf-8")
    existing_skill.write_text("---\nname: custom-skill\ndescription: keep me\n---\nBody\n", encoding="utf-8")
    existing_hook.write_text('{"version": 1, "hooks": {}}\n', encoding="utf-8")
    gitignore.write_text("node_modules/\ndist/\n", encoding="utf-8")

    installer = SWF_ROOT / "scripts" / "install_swf.py"
    assert os.access(installer, os.X_OK)

    proc = subprocess.run(
        [PYTHON_BIN, str(installer), "--target", str(scratch_repo), "--verify", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    result = json.loads(proc.stdout)
    assert result["ok"] is True
    assert result["install"]["gitignore_updated"] is True
    assert result["verify"]["verified"] is True

    # Non-SWF files must remain intact.
    assert "existing-domain" in existing_agent.read_text(encoding="utf-8")
    assert "custom-skill" in existing_skill.read_text(encoding="utf-8")
    assert existing_hook.read_text(encoding="utf-8").strip() == '{"version": 1, "hooks": {}}'

    # .gitignore preserved original lines and appended .swf/.
    gi_lines = gitignore.read_text(encoding="utf-8").splitlines()
    assert "node_modules/" in gi_lines
    assert "dist/" in gi_lines
    assert ".swf/" in gi_lines

    # Second run is idempotent on .gitignore.
    proc2 = subprocess.run(
        [PYTHON_BIN, str(installer), "--target", str(scratch_repo), "--verify", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr or proc2.stdout
    result2 = json.loads(proc2.stdout)
    assert result2["install"]["gitignore_updated"] is False
    assert result2["verify"]["verified"] is True

    # Installed swf_ctl.py validates installed PLAYBOOK.template.md cleanly.
    val_proc = subprocess.run(
        [
            PYTHON_BIN,
            str(scratch_repo / "scripts" / "swf_ctl.py"),
            "validate-playbook",
            "--standalone",
            "--playbook",
            str(scratch_repo / ".github" / "skills" / "swf" / "templates" / "PLAYBOOK.template.md"),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert val_proc.returncode == 0, val_proc.stderr or val_proc.stdout
    assert json.loads(val_proc.stdout)["valid"] is True


def test_public_release_hygiene_and_portability() -> None:
    """Verify .gitignore coverage, portable hook invocation, and absence of host-specific paths."""
    gitignore_path = SWF_ROOT / ".gitignore"
    assert gitignore_path.is_file(), "SWF repository must include a .gitignore for public sharing"
    gi_lines = {ln.strip() for ln in gitignore_path.read_text(encoding="utf-8").splitlines() if ln.strip()}
    for required_entry in (".swf/", ".scratch/", "AccessHub/", "node_modules/", ".env", "__pycache__/"):
        assert required_entry in gi_lines, f".gitignore missing required entry: {required_entry}"

    guards_raw = (SWF_ROOT / ".github" / "hooks" / "swf-guards.json").read_text(encoding="utf-8")
    assert "python3 " in guards_raw
    assert "/usr/bin/" + "python3" not in guards_raw

    skip_dirs = {"AccessHub", "node_modules", "__pycache__", ".pytest_cache", ".swf", ".scratch", ".vite", ".git", ".venv"}
    forbidden_patterns = (
        ("hardcoded user home path", re.compile(r"(?:^|[\s\"'(`=])/(?:home|Users)/[A-Za-z0-9_.-]+/")),
        ("hardcoded /usr/bin/python3", re.compile(r"/usr/bin/" + r"python3\b")),
        ("parent workspace venv path", re.compile(r"\.\./\.\./\.venv/bin/python3")),
        ("parent workshop checkout path", re.compile(r"projects/workshop/")),
    )

    offenders: list[str] = []
    for path in sorted(SWF_ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(SWF_ROOT)
        if any(part in skip_dirs for part in rel.parts):
            continue
        if rel == Path("tests/test_swf_bundle.py"):
            continue
        text = path.read_text(encoding="utf-8")
        for label, rx in forbidden_patterns:
            if rx.search(text):
                offenders.append(f"{rel}: {label}")

    assert offenders == [], "Public-release portability violations:\n" + "\n".join(offenders)

