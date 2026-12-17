# Software Factory (SWF)

A portable, deterministic **Software Factory (SWF)** bundle that turns a GitHub Issue or feature request into a validated milestone Playbook, executes **Build → Review → Test** per milestone with automated failure remediation, enforces fail-closed guardrails via hooks, and completes Stage 4 Remote GitHub Copilot PR review, automated fix cycles, and gated merge.

SWF works in two modes:
1. **Factory Mode** — Clone this repository and run SWF from the repo root targeting any repository (`--target-repo /path/to/your-repo`, or an optional local `./AccessHub` workshop testbed).
2. **Installed / Plugin Mode** — Install into any team repository with `scripts/install_swf.py` or `copilot plugin install .` without disturbing existing `.github/` assets.

---

## Quick Start

### Prerequisites & Supported Platforms
- **Operating Systems**: Linux, macOS, or Windows via **WSL2** or **Git Bash** (with `bash` and `python3` on `PATH`).
- **Tools**: Python 3.10+ (standard library only for all SWF scripts), Git 2.30+, and GitHub Copilot CLI (or VS Code with Copilot Chat). `gh` CLI is needed only for optional `--live` GitHub PR runs.

### 1. Clone & Verify Bundle Integrity (30 seconds)

```bash
git clone https://github.com/mhreficode/SWF.git swf
cd swf
./bin/swf_copilot.sh --check
```

### 2. Run SWF from the CLI (Factory Mode)

Point SWF at **any** local git repository (or optionally clone the workshop sample app [`AccessHub`](https://github.com/mhreficode/AccessHub) into `./AccessHub`, run `npm install`, and lock its push URL with `git -C ./AccessHub remote set-url --push origin DISABLED_NO_PUSH`):

```bash
./bin/swf_copilot.sh --target-repo /path/to/your-repo
```

Inside the interactive session, invoke the `/swf` skill:

```text
/swf Add service search filter validation and helper --time 35m --repo /path/to/your-repo
```

> **Safe PR Default**: Stage 4 PR creation, Remote Copilot review, and merge default to `--dry-run` against a local bare git remote under `.swf/`. Pass `--live` (and confirm `--allow-live-repo <owner/repo>`) **only** when targeting a live GitHub repository you intend to push and merge to.

### 3. Run SWF from VS Code

1. Open the cloned SWF repository folder in VS Code (`.vscode/settings.json` pre-enables custom agents, skills, and hooks).
2. Open Chat in Agent mode and run:
   ```text
   /swf <issue-number, URL, or feature description> [--time 45m] [--repo /path/to/your-repo] [--live]
   ```

### 4. Install SWF into Any Team Repository

**Option A — Portable Installer Script (preserves existing `.github/` files and adds `.swf/` to `.gitignore`):**

```bash
python3 scripts/install_swf.py \
  --target /path/to/your-repo \
  --verify
```

Preview without writing files:

```bash
python3 scripts/install_swf.py \
  --target /path/to/your-repo \
  --dry-run --json
```

**Option B — Copilot CLI Plugin Install (`plugin.json`):**

```bash
copilot plugin install .
```

---

## Architecture

### Mermaid Lifecycle Flow

```mermaid
flowchart TD
    Intake["/swf Issue or Feature Request"] --> Init["swf_ctl.py init --create-branch"]
    Init --> Plan["Stage 1: swf-planner\nWrites PLAYBOOK.md\n(150K–200K max per milestone)"]
    Plan --> Validate["swf_ctl.py validate-playbook"]
    Validate -->|Invalid| Plan
    Validate -->|Valid| Build

    subgraph MilestoneLoop["Stage 2 & 3: Per-Milestone Loop (M1 .. Mk)"]
        Build["swf-executor (mode: background)\nImplements Mi -> record-build --executor-agent-id"] --> Review["swf-reviewer (mode: background)\nDiff vs Playbook -> record-review"]
        Review -->|"REJECT (fix_size=small)\nWarm write_agent reuse"| Build
        Review -->|"REJECT (fix_size=large)\nFresh swf-executor"| Build
        Review -->|"PASS (warm delta on re-check)"| Test["swf-tester (mode: background)\nRuns commands -> record-test"]
        Test -->|"FAIL (<= max_fix_attempts)"| Replan["Stage 3: swf-planner (Remediation)\nrecord-replan\nrequires_review_after_fix=false (default)"]
        Test -->|"FAIL (> max_fix_attempts)"| Halt["halt_escalate (exit 2)"]
        Replan -->|"fix_size=small -> warm executor\nfix_size=large -> fresh executor"| FixBuild["fix_build (swf-executor)"]
        FixBuild -->|"default: skip review"| Test
        FixBuild -->|"opt-in: --requires-review-after-fix"| Review
        Test -->|"PASS (next Mi)"| Build
    end

    Test -->|"PASS (all Mi done -> awaiting_pr)"| Release["Stage 4: swf-release\nswf_pr.py gate-cycle"]
    Release -->|"exit 10: Actionable Copilot threads"| PRFix["swf-executor fixes -> swf-tester verifies\ncommit -> push -> swf_pr.py resolve-threads"]
    PRFix --> Release
    Release -->|"exit 0: Approved + 0 threads + CI green\napproved_sha == head_sha"| Merge["Merged -> state.json status=merged\nnext-action == complete"]
```

### ASCII Control Plane & Guardrails Architecture

```text
+------------------------------------------------------------------------------+
|  Entry: /swf skill (.github/skills/swf/SKILL.md) -> swf-orchestrator         |
+--------------------------------------+---------------------------------------+
                                       |
         +-----------------------------+-----------------------------+
         v                                                           v
+-----------------------------------+     +------------------------------------+
| Deterministic Control Plane       |     | Deterministic Guardrail Hooks      |
| scripts/swf_ctl.py                |     | .github/hooks/swf-guards.json      |
| - init, validate-playbook         |     | hooks/swf_hook.py                  |
| - next-action (single source of   |     | - preToolUse: fail-closed allow/   |
|   truth for phase transitions)    |     |   deny, /tmp & workspace bounds,   |
| - record-build / review / test    |     |   role confinement (.swf/ only for |
| - record-replan / record-pr       |     |   planner/reviewer/tester), secret |
| - atomic .swf/runs/<id>/state.json|     |   scan, protected-branch & merge   |
+-----------------------------------+     |   gate enforcement                 |
                                          | - postToolUse: JSONL audit log     |
+-----------------------------------+     | - sessionStart: active-run banner  |
| Stage 4 PR & Review Engine        |     +------------------------------------+
| scripts/swf_pr.py                 |
| - --dry-run (local bare remote)   |     +------------------------------------+
| - --live --allow-live-repo <o/r>  |     | Target Repository (.swf/ artifacts)|
| - push, open-pr, request-review,  |     | .swf/current_run                   |
|   wait-review, resolve-threads,   |     | .swf/runs/<run-id>/PLAYBOOK.md     |
|   merge, gate-cycle               |     | .swf/runs/<run-id>/state.json      |
+-----------------------------------+     | .swf/runs/<run-id>/milestones/mN/  |
                                          +------------------------------------+
```

---

## Directory Map

```text
swf/
├── AGENTS.md                           # Quick agent orientation for repo sessions
├── PROJECT_KNOWLEDGE.md                # Architecture summary & testbed safety notes
├── README.md                           # This guide
├── .gitignore                          # Excludes .swf/, .scratch/, AccessHub/, caches, .env
├── plugin.json                         # Copilot CLI plugin manifest
├── bin/
│   └── swf_copilot.sh                  # Safe launcher & --check bundle validator
├── scripts/
│   ├── swf_ctl.py                      # Control plane, Playbook validator & state machine
│   ├── swf_pr.py                       # Stage 4 PR push, Remote Copilot review & merge engine
│   └── install_swf.py                  # Portable installer & --verify checker for target repos
├── hooks/
│   └── swf_hook.py                     # preToolUse / postToolUse / sessionStart guardrails
├── .github/
│   ├── copilot-instructions.md         # Repository-wide SWF operating invariants
│   ├── copilot/settings.json           # Local-only agents, hooks enabled, no co-author trailer
│   ├── hooks/swf-guards.json           # Hook registration using $COPILOT_HOOK_DIR
│   ├── skills/swf/
│   │   ├── SKILL.md                    # /swf skill definition and step-by-step protocol
│   │   ├── templates/PLAYBOOK.template.md
│   │   └── references/lifecycle-protocol.md
│   └── agents/
│       ├── swf-orchestrator.agent.md
│       ├── swf-planner.agent.md
│       ├── swf-executor.agent.md
│       ├── swf-reviewer.agent.md
│       ├── swf-tester.agent.md
│       └── swf-release.agent.md
├── .vscode/settings.json               # VS Code skills, custom agents, and hooks config
├── .copilot/mcp-config.json            # MCP server configuration stub
├── docs/
│   ├── BUILD_PLAYBOOK.md               # Playbook used to build SWF itself
│   └── WORKSHOP_GUIDE.md               # 2-3 hour facilitator & participant workshop guide
├── exercises/
│   ├── 01-happy-path.md                # Lab 1: End-to-end happy path on a workshop testbed
│   ├── 02-test-failure-replan.md       # Lab 2: Test failure -> replan -> fast fix
│   └── 03-copilot-pr-review-loop.md    # Lab 3: Stage 4 Remote Copilot PR review loop
└── tests/
    ├── test_swf_ctl.py                 # Control plane & Playbook validator tests
    ├── test_swf_hooks.py               # Hook guardrails & role confinement tests
    ├── test_swf_pr.py                  # Stage 4 PR dry-run & mocked live tests
    ├── test_swf_bundle.py              # Bundle schema, agent frontmatter & installer tests
    └── test_e2e_accesshub.py           # Optional AccessHub E2E verification (runs when ./AccessHub exists)
```

---

## Subagent & Model Allocation

| Agent | Primary / Fallback Model | Reasoning | Write Scope (Hook-Enforced) | Warm Reuse Policy |
| :--- | :--- | :---: | :--- | :--- |
| `swf-orchestrator` | `claude-sonnet-5.5` / `claude-opus-5.5` | `high` | Control plane calls (`swf_ctl.py`, `swf_pr.py`) | Session coordinator |
| `swf-planner` | `claude-opus-5.5` / `gemini-4-carbon` | `high` | `.swf/` only (`PLAYBOOK.md`, remediation plans) | Fresh per planning or failure-remediation cycle |
| `swf-executor` | `claude-sonnet-5.5` / `gemini-4-neon` | `high` | Target repo source & tests + `.swf/runs/<id>/milestones/mN/` | **Warm per milestone** (`mode: "background"`); reused via `write_agent` on small fixes |
| `swf-reviewer` | `claude-haiku-5.5` | default | `.swf/` only (`review-report.md`) | **Warm per milestone** (`mode: "background"`); delta verification via `write_agent` after fixes |
| `swf-tester` | `claude-haiku-5.5` | default | `.swf/` only (`test-report.md`) | **Warm per milestone** (`mode: "background"`); delta + regression verification via `write_agent` after fixes |
| `swf-release` | `claude-sonnet-5.5` / `claude-haiku-5.5` | default | Git push, PR metadata, thread resolution, gated merge | Fresh for Stage 4 release & review rounds |

### Warm-Executor Reuse & Warm-Reviewer/Tester Delta-Verification Rules

SWF avoids paying cold-start context penalties on small same-milestone iterations while preserving strict isolation across milestones:

1. **Same-Executor Fast Fix Rule**:
   - Launch a fresh `swf-executor` with `mode: "background"` at the start of every milestone `M_i` and persist its ID via `swf_ctl.py record-build --milestone <N> --executor-agent-id <agent_id>`.
   - When `swf-reviewer` returns `REJECT` with `FIX_SIZE: small` (or `swf-planner` remediation sets `--fix-size small`, the default), `swf_ctl.py next-action` returns `reuse_executor_agent_id: "<agent_id>"`.
   - The orchestrator routes the targeted fix to **that warm milestone `swf-executor` via `write_agent`** so it keeps full file context and applies the fix quickly.
   - Spawn a **brand-new `swf-executor`** only when advancing to the next milestone `M_{i+1}` OR when `fix_size == "large"` (which sets `reuse_executor_agent_id: null`).

2. **Warm-Reviewer & Tester Delta-Verification Rule**:
   - Launch each milestone's `swf-reviewer` and `swf-tester` in `mode: "background"` as well.
   - After a milestone fix (from a review `REJECT` or a test-failure remediation), route follow-up verification back to **that same milestone `swf-reviewer` or `swf-tester` via `write_agent`**, scoped strictly to verifying the reported issue(s) plus targeted regression checks instead of re-auditing the entire milestone from scratch.
   - Spawn fresh `swf-reviewer` and `swf-tester` instances only when advancing to the next milestone `M_{i+1}`.

---

## Token-Budget & Playbook Sizing Rules

`scripts/swf_ctl.py validate-playbook` enforces Playbook discipline before any code is written:

- **Token Budget**: `150K–200K` max per milestone (`150,000` recommended ceiling; validator hard limit `200,000` tokens — `> 200,000` fails validation with exit `1`).
- **Cohesive Decomposition**: `2..8` milestones by default (pass `--allow-large` only for multi-subsystem initiatives of `1..20` milestones). Avoid trivial single-file micro-milestones and unwieldy monoliths.
- **Explicit Timeline**: Every milestone declares `Build: Xm | Review & Test: Ym | Total: Zm`. When `--target-minutes` is provided, the sum across milestones must not exceed the budget; when omitted, `swf-planner` proposes a fast, realistic schedule.
- **Mandatory Sections**: Every milestone must contain a non-empty `### Exact Build Plan` and `### Tests & Pass/Fail Criteria`.
- **Artifact Ceiling**: Subagents write detailed outputs to `<target-repo>/.swf/runs/<run-id>/` and keep inline handoffs concise (`<= 12 KB`). Never read or write `/tmp`.

---

## Failure Remediation Rules

When `swf-tester` reports `TEST_VERDICT: FAIL`:

1. `swf_ctl.py record-test --milestone <N> --verdict FAIL` increments `fix_attempts`.
   - If `fix_attempts > max_fix_attempts` (default `3`), the milestone halts (`status: "halted"`, `next-action` returns `halt_escalate`, exit `2`) so the operator can intervene cleanly.
   - Otherwise, `next-action` transitions to `action: "replan"` (`swf-planner`).
2. A fresh `swf-planner` inspects `PLAYBOOK.md`, `test-report.md`, and `git diff`, writes `.swf/runs/<run-id>/milestones/m<N>/remediation-<attempt>.md`, and optionally updates `PLAYBOOK.md` (re-running `validate-playbook` preserves `fix_attempts` and `executor_agent_id` for existing milestones while preventing deletion of `done` milestones).
3. `swf_ctl.py record-replan --milestone <N>` defaults to:
   - `requires_review_after_fix: false` — after `fix_build` completes (`record-build`), `next-action` transitions **directly to `test` (`swf-tester`), skipping redundant review**. Pass `--requires-review-after-fix` only when the remediation alters architecture, public contracts, or security boundaries.
   - `fix_size: "small"` — reuses the warm milestone `swf-executor` via `reuse_executor_agent_id`. Pass `--fix-size large` to start a fresh executor.

---

## Stage 4: Remote GitHub Copilot PR Review, Auto-Fix & Gated Merge

Once all milestones reach `done`, `state.json` transitions to `status: "awaiting_pr"` and `next-action` dispatches `swf-release` (`pr_push_review_merge`).

### Gate Cycle (`scripts/swf_pr.py gate-cycle`)

`gate-cycle` executes `push -> open-pr -> request-review -> wait-review -> merge`:

```bash
# Safe workshop/local dry-run (default) — pushes & merges into a local bare git remote
python3 scripts/swf_pr.py gate-cycle \
  --repo ./worktree \
  --dry-run \
  --mock-dir ./worktree/.swf/runs/<run-id>/pr/mock \
  --mock-scenario two_round

# Live GitHub PR + Remote GitHub Copilot Code Review (explicit opt-in only)
python3 scripts/swf_pr.py gate-cycle \
  --repo /path/to/repo \
  --live \
  --allow-live-repo owner/repo
```

### Exit Code Handling

- **Exit `0`**: Remote Copilot (`copilot-pull-request-reviewer[bot]`) approved the current `head_sha` with `0` unresolved threads, CI checks passed, and the PR merged cleanly (`state.json` `status: "merged"`, `next-action == "complete"`).
- **Exit `10` (`ACTIONABLE_REVIEW_COMMENTS`)**:
  1. Read `.swf/runs/<run-id>/pr/round-<n>.json` for `actionable_threads`.
  2. Apply targeted fixes with `swf-executor` and verify with `swf-tester`.
  3. Commit the fix so git `HEAD` SHA advances (`resolve-threads --reason fixed` refuses exit `2` if `HEAD` has not advanced!).
  4. Push (`swf_pr.py push ...`) and resolve addressed threads (`swf_pr.py resolve-threads --thread-ids <id1,id2> ...`).
  5. Re-run `swf_pr.py gate-cycle ...` until exit `0`.
- **Exit `2` (`GATE_REFUSED`)**: Merge gate blocked. Both `swf_pr.py`, `swf_ctl.py record-pr --merged`, and `hooks/swf_hook.py` enforce:
  1. All milestones in `state.json` are `done`.
  2. `pr.copilot_approved == true`.
  3. `pr.unresolved_threads == 0`.
  4. `pr.ci_passed == true`.
  5. `pr.head_sha == pr.approved_sha == current git HEAD` (recorded via `--head-sha` and `--approved-sha`).

---

## Verification & Testing

Run the test suite (unit, hooks, PR engine, bundle integrity, and optional `AccessHub` E2E when `./AccessHub` is present):

```bash
python3 -m pytest tests -v
```

> **Note**: All SWF runtime scripts (`scripts/*.py`, `hooks/swf_hook.py`) use Python 3.10+ standard library only. Install `pytest` inside a local virtual environment (`python3 -m venv .venv && .venv/bin/pip install pytest`) if you want to run the test suite locally.

Verify bundle health (and optional `./AccessHub` safety lock if you cloned the workshop sample app):

```bash
./bin/swf_copilot.sh --check
# Optional — if using a local ./AccessHub workshop checkout:
git -C AccessHub status --porcelain                 # expected: empty
git -C AccessHub remote get-url --push origin       # expected: DISABLED_NO_PUSH
```

See [docs/WORKSHOP_GUIDE.md](docs/WORKSHOP_GUIDE.md) and [exercises/](exercises/) for hands-on training labs.
