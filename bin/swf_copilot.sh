#!/usr/bin/env bash
set -euo pipefail

SWF_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON_BIN="${SWF_PYTHON:-}"
if [[ -z "${PYTHON_BIN}" ]]; then
  if [[ -x "${SWF_ROOT}/.venv/bin/python3" ]]; then
    PYTHON_BIN="${SWF_ROOT}/.venv/bin/python3"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  else
    echo "ERROR: 'python3' not found on PATH. Set SWF_PYTHON or install Python 3.10+." >&2
    exit 1
  fi
fi

TARGET_REPO=""
CHECK_ONLY=0
EXTRA_ARGS=()

usage() {
  cat <<'EOF'
Usage: bin/swf_copilot.sh [--target-repo <path>] [--check] [-- <copilot args...>]

Options:
  --target-repo <path>   Set SWF_TARGET_REPO and grant Copilot trusted access via --add-dir
  --check                Validate SWF scripts, hooks, skill, templates, agents, and configs without starting Copilot
  -h, --help             Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target-repo)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --target-repo requires a directory path" >&2
        exit 1
      fi
      TARGET_REPO="$2"
      shift 2
      ;;
    --check)
      CHECK_ONLY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      EXTRA_ARGS+=("$@")
      break
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

validate_target_repo() {
  local raw_target="$1"
  if [[ ! -d "${raw_target}" ]]; then
    echo "ERROR: --target-repo directory does not exist: ${raw_target}" >&2
    return 1
  fi
  local abs_target
  abs_target="$(cd "${raw_target}" && pwd)"
  if ! "${PYTHON_BIN}" -B -c "import importlib.util, pathlib, sys; spec = importlib.util.spec_from_file_location('h', sys.argv[1]); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); sys.exit(0 if mod._is_safe_target_root(pathlib.Path(sys.argv[2]).resolve()) else 1)" "${SWF_ROOT}/hooks/swf_hook.py" "${abs_target}"; then
    echo "ERROR: Refusing unsafe --target-repo path (system, temp, home, or secret root): ${abs_target}" >&2
    return 1
  fi
  ABS_TARGET="${abs_target}"
  return 0
}

run_check() {
  echo "[SWF Check] Bundle root: ${SWF_ROOT}"
  echo "[SWF Check] Python: ${PYTHON_BIN}"

  local py_scripts=(
    "${SWF_ROOT}/scripts/swf_ctl.py"
    "${SWF_ROOT}/scripts/swf_pr.py"
    "${SWF_ROOT}/scripts/install_swf.py"
    "${SWF_ROOT}/hooks/swf_hook.py"
  )
  for script in "${py_scripts[@]}"; do
    if [[ ! -f "${script}" ]]; then
      echo "ERROR: Missing script: ${script}" >&2
      return 1
    fi
    "${PYTHON_BIN}" -B -c "import ast, sys; ast.parse(open(sys.argv[1], encoding='utf-8').read(), filename=sys.argv[1])" "${script}"
  done

  local json_files=(
    "${SWF_ROOT}/.github/hooks/swf-guards.json"
    "${SWF_ROOT}/.github/copilot/settings.json"
    "${SWF_ROOT}/.vscode/settings.json"
    "${SWF_ROOT}/.copilot/mcp-config.json"
    "${SWF_ROOT}/plugin.json"
  )
  for jf in "${json_files[@]}"; do
    if [[ ! -f "${jf}" ]]; then
      echo "ERROR: Missing JSON file: ${jf}" >&2
      return 1
    fi
    "${PYTHON_BIN}" -B -c "import json, sys; json.load(open(sys.argv[1], encoding='utf-8'))" "${jf}"
  done

  local required_docs=(
    "${SWF_ROOT}/.github/skills/swf/SKILL.md"
    "${SWF_ROOT}/.github/skills/swf/templates/PLAYBOOK.template.md"
    "${SWF_ROOT}/.github/skills/swf/references/lifecycle-protocol.md"
    "${SWF_ROOT}/.github/copilot-instructions.md"
    "${SWF_ROOT}/AGENTS.md"
  )
  for doc in "${required_docs[@]}"; do
    if [[ ! -s "${doc}" ]]; then
      echo "ERROR: Missing or empty file: ${doc}" >&2
      return 1
    fi
  done

  local agents=(
    "swf-orchestrator.agent.md"
    "swf-planner.agent.md"
    "swf-executor.agent.md"
    "swf-reviewer.agent.md"
    "swf-tester.agent.md"
    "swf-release.agent.md"
  )
  for ag in "${agents[@]}"; do
    local ag_path="${SWF_ROOT}/.github/agents/${ag}"
    if [[ ! -s "${ag_path}" ]]; then
      echo "ERROR: Missing agent file: ${ag_path}" >&2
      return 1
    fi
    if ! head -n 1 "${ag_path}" | grep -qx -- "---"; then
      echo "ERROR: Agent file missing YAML frontmatter: ${ag_path}" >&2
      return 1
    fi
  done

  "${PYTHON_BIN}" -B "${SWF_ROOT}/scripts/swf_ctl.py" validate-playbook \
    --standalone \
    --playbook "${SWF_ROOT}/.github/skills/swf/templates/PLAYBOOK.template.md" \
    --json >/dev/null

  "${PYTHON_BIN}" -B "${SWF_ROOT}/scripts/swf_pr.py" --help >/dev/null
  "${PYTHON_BIN}" -B "${SWF_ROOT}/scripts/install_swf.py" --help >/dev/null

  if [[ -n "${TARGET_REPO}" ]]; then
    validate_target_repo "${TARGET_REPO}"
  fi

  echo "[SWF Check] OK — all scripts, hooks, configs, skill, template, and 6 custom agents verified."
}

if [[ "${CHECK_ONLY}" -eq 1 ]]; then
  run_check
  exit 0
fi

if [[ -z "${TARGET_REPO}" && ! -e "${SWF_ROOT}/.git" && -e "${SWF_ROOT}/AccessHub/.git" ]]; then
  TARGET_REPO="${SWF_ROOT}/AccessHub"
fi

ABS_TARGET=""
if [[ -n "${TARGET_REPO}" ]]; then
  validate_target_repo "${TARGET_REPO}"
fi

if ! command -v copilot >/dev/null 2>&1; then
  echo "ERROR: 'copilot' CLI not found on PATH." >&2
  exit 1
fi

HAS_AGENT=0
for arg in "${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}"; do
  case "$arg" in
    --agent|--agent=*) HAS_AGENT=1 ;;
  esac
done

export SWF_BUNDLE_ROOT="${SWF_ROOT}"
CMD=(
  copilot
  -C "${SWF_ROOT}"
  --no-custom-instructions
  --disallow-temp-dir
  --deny-tool "shell(sudo)"
  --deny-tool "shell(sudo:*)"
  --deny-tool "shell(git push --force)"
  --deny-tool "shell(git push -f)"
  --deny-tool "shell(git push origin main)"
  --deny-tool "shell(git push origin HEAD:main)"
  --deny-tool "shell(gh repo delete)"
  --deny-tool "shell(gh repo delete:*)"
  --deny-tool "shell(rm -rf /)"
)

if [[ "${HAS_AGENT}" -eq 0 ]]; then
  CMD+=(--agent swf-orchestrator)
fi

if [[ -n "${ABS_TARGET}" ]]; then
  export SWF_TARGET_REPO="${ABS_TARGET}"
  CMD+=(--add-dir "${ABS_TARGET}")
fi

if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
  CMD+=("${EXTRA_ARGS[@]}")
fi

exec "${CMD[@]}"
