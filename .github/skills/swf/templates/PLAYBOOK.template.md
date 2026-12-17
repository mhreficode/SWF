# SWF Milestone Playbook Template

> Copy this template to `<target-repo>/.swf/runs/<run-id>/PLAYBOOK.md`, fill in each milestone for the target issue or feature request, and validate with:
> `python3 scripts/swf_ctl.py validate-playbook --playbook <path-to-PLAYBOOK.md> [--target-minutes <N>] --json`

## Overview
- **Issue / Feature Request**: `#<number> — <short title>`
- **Target Repository**: `<repo-path>`
- **Feature Branch**: `swf/<slug>`
- **Target Timeline**: `<total minutes>m` (or Planner-proposed fast, high-quality estimate)

---

## Milestone 1: Core Data Model, Types & Validation

### Token Budget
- `120,000` tokens (`<= 150,000` target; validator hard ceiling `200,000`).

### Estimated Time
- `Build: 12m | Review & Test: 6m | Total: 18m`

### Exact Build Plan
- Inspect existing domain types, schema definitions, and validation modules in the target repository.
- Implement the new data model fields, schema migration (if applicable), and strict input validators with explicit edge-case handling for null, empty, and out-of-range inputs.
- Export typed interfaces consumed by Milestone 2 service and API handlers without breaking existing callers.
- Write build summary artifact to `.swf/runs/<run-id>/milestones/m1/build-summary.md`.

### Tests & Pass/Fail Criteria
- Command: Run unit tests covering model serialization, boundary values, and invalid payload rejection.
- Pass Criteria: Exit code `0`; all existing unit tests remain green; new tests cover valid input, missing required fields, malformed values, and boundary limits.
- Fail Criteria: Any non-zero exit code, type error, regression in existing tests, or unvalidated edge case.

---

## Milestone 2: Service Logic, Route Wiring & Error Handling

### Token Budget
- `140,000` tokens (`<= 150,000` target; validator hard ceiling `200,000`).

### Estimated Time
- `Build: 15m | Review & Test: 7m | Total: 22m`

### Exact Build Plan
- Implement business logic in the service layer using the types and validators created in Milestone 1.
- Wire API routes/controllers with authorization checks, consistent HTTP status codes, structured error responses, and audit logging where required by repository conventions.
- Add integration tests verifying happy paths, unauthorized/forbidden access, conflict handling, and idempotency.
- Write build summary artifact to `.swf/runs/<run-id>/milestones/m2/build-summary.md`.

### Tests & Pass/Fail Criteria
- Command: Run service and API integration test suites plus linter/typecheck.
- Pass Criteria: Exit code `0`; every new endpoint returns expected payloads and status codes; authz and error-handling tests pass with zero warnings or lint errors.
- Fail Criteria: Any failing integration test, unhandled exception, authorization bypass, or type/lint failure.

---

## Milestone 3: UI Integration, End-to-End Verification & Documentation

### Token Budget
- `130,000` tokens (`<= 150,000` target; validator hard ceiling `200,000`).

### Estimated Time
- `Build: 12m | Review & Test: 8m | Total: 20m`

### Exact Build Plan
- Connect frontend/client components or CLI entry points to the Milestone 2 endpoints with loading, empty, and error states.
- Add component/E2E tests verifying the full user flow from input through persisted state and rendered output.
- Update relevant repository documentation and changelog notes concisely without introducing unrelated edits.
- Write build summary artifact to `.swf/runs/<run-id>/milestones/m3/build-summary.md`.

### Tests & Pass/Fail Criteria
- Command: Run full repository test suite (unit + integration + frontend/E2E) and build check.
- Pass Criteria: Exit code `0`; 100% of existing and newly added test suites pass; production build succeeds cleanly and `git diff` stays strictly within planned scope.
- Fail Criteria: Any test failure, broken build, leftover scratch files, or out-of-scope file modifications.
