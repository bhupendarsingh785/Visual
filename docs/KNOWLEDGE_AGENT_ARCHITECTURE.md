# VISUAL Knowledge Agent — implementation architecture

## Scope and operating contract

This document describes the existing GitHub-backed VISUAL agent and the incremental secure-release implementation. It is not a claim that every adapter or device capability is complete.

VISUAL already has a Python Android/Termux runtime, public Knowledge Base, research collection, durable development tasks, self-intelligence audit/proposals, an isolated execution adapter, and a Planner → Coder → Tester → Security Reviewer evidence workflow.

The target control model is hybrid:
- Routine research, planning, workspace edits, static checks, isolated tests, candidate packaging, reports and backups may run autonomously within bounded task workspaces.
- Owner approval is required before changes to the live VISUAL installation, repository publication/merge, credential or permission changes, paid services, public deployment, external account actions, destructive actions, or production releases.
- Emergency stop and pause must remain available to the owner.
- The agent cannot grant itself additional permissions or mark its own review as owner approval.

## Logical architecture

Owner Control → Master Orchestrator → Task Ledger → Research & Knowledge → Planner → Coder → Isolated Tester → Security Review → Release Candidate → Owner Approval → Publisher/Deployer

### Existing modules

| Module | Responsibility | Current boundary |
|---|---|---|
| plugins/knowledge_base/ | Source catalog, metadata collection, ingestion, SQLite/FTS search and provenance | Metadata collection is not full-text mirroring or model training |
| plugins/autonomous_development/autonomous_development_engine.py | Durable tasks, events, source ledger, task workspace, hashes and static validation | Workspace is not an OS security boundary |
| plugins/autonomous_development/execution_engine.py | Docker-based isolated Python/Node test profiles | Fails closed if the required preloaded container runtime is unavailable |
| plugins/autonomous_development/orchestration_engine.py | Durable Planner/Coder/Tester/Security Reviewer state and evidence gates | Role state is not proof of four independent LLM agents or an independent SAST/DAST scan |
| plugins/self_intelligence/ | Runtime inventory, audit snapshots and measurable improvement proposals | Observational; does not self-authorize code changes |
| .github/workflows/visual-tests.yml | Multi-version CI, import checks and subsystem tests | Hosted CI does not prove physical Android behavior or live provider connectivity |
| scripts/visual-control-bridge.py | Narrow GitHub issue-queue bridge | Explicit allowlist only; no arbitrary shell/Python execution |

### New module in this change

plugins/autonomous_development/release_engine.py

- Builds a deterministic ZIP release candidate only after the orchestration workflow reaches awaiting_owner_approval.
- Rejects stale workspace hashes, symlinks, unsafe file types, credential filenames and secret-like credential material.
- Applies bounded file-count, per-file and total-uncompressed-size limits.
- Adds an embedded release manifest containing each path, byte size and SHA-256.
- Writes an external manifest and archive SHA-256 sidecar atomically.
- Reopens the archive and verifies CRC, inventory, manifest equality, file sizes and per-file hashes.
- Does not publish, install, deploy, merge or modify the live VISUAL source tree.

Tools:
- dev_task_package_release(task_id)
- dev_task_verify_release(task_id)

## Task lifecycle

1. Create a durable task and define constraints, deliverables and measurable acceptance criteria.
2. Research authoritative sources and record URL, title, summary and evidence in the task ledger.
3. Plan the architecture and identify dependencies, threat model and test strategy.
4. Implement only in the task workspace; never write generated code into the live installation.
5. Run static validation and inspect every artifact and workspace hash.
6. Run declared tests in the isolated execution adapter. If the adapter is unavailable, record BLOCKED/UNAVAILABLE; never execute untrusted generated code directly as the Termux user.
7. Run an independent security review against secrets, dependencies, permissions, sandboxing, data flow and authentication. A checklist alone is not a substitute for actual scanners.
8. Recompute the workspace hash after tests and review. Any change invalidates prior evidence and forces re-validation.
9. Build and verify a deterministic release candidate.
10. Pause for owner approval before publishing, installing, merging or deploying.
11. Preserve the previous stable release and a tested rollback path before production activation.

## Approval policy

| Action | Default |
|---|---|
| Read public sources, index permitted metadata, search local knowledge | Autonomous, bounded |
| Create task workspace, write task files, run static checks | Autonomous |
| Run code in configured isolated runner | Autonomous, no secrets/network, bounded |
| Build and verify local release candidate | Autonomous after evidence gates |
| Modify live VISUAL core or runtime permissions | Owner approval |
| Push public code, merge PR, publish package or deploy | Owner approval |
| Change credentials, connect external account, spend money | Owner approval |
| Delete data, overwrite stable release or remove backup | Owner approval; recovery plan required |

## Required evidence and status semantics

Every stage emits durable evidence with task ID, timestamp, actor, result and workspace fingerprint.

- PASS: the exact check ran and evidence was retained.
- FAIL: the check ran and failed.
- BLOCKED: required tool, credential, device, service or permission is unavailable.
- NOT TESTED: no valid test was run.
- PARTIAL: only a subset was verified.

Never convert BLOCKED, NOT TESTED or PARTIAL into PASS. “No known defect found” is not “zero defects guaranteed.”

## Security and packaging invariants

- Secrets never enter source control, task artifacts, logs, packages or CI artifacts.
- Generated code never receives host credentials or unrestricted network by default.
- Plugin import namespaces are not a process/OS isolation boundary.
- Task workspaces are not a sandbox; only the configured isolated runner is an execution boundary.
- Package creation is not release approval.
- Every package must have a manifest, per-file hashes, archive hash, CRC verification and a reproducible build procedure.
- A package must be rejected if it contains unsafe paths, symlinks, duplicate members, credential material or unbounded content.
- Rollback must restore the previous verified release and verify it after restoration.

## Explicit implementation gaps — do not claim complete

1. A restricted plugin worker process with narrow RPC capabilities and filesystem/network/secret isolation is still required before untrusted plugins can be loaded safely.
2. The orchestration roles need actual independent agent invocations, typed role-specific tool grants, budgets, retry policies and adversarial review. Durable role state alone is not multi-agent execution.
3. Independent dependency/SBOM, SAST, secret, DAST and license scanners must be wired to real tools and produce retained evidence.
4. Playwright/browser, Android emulator/device, API contract, disposable database, load and staging-deployment adapters need executable implementations and fixtures.
5. Physical Android/Termux permission, microphone, camera, Doze, reboot, battery and thermal tests must be performed on the target phone.
6. Live provider checks require the owner's configured credentials and must record quota-aware results without exposing keys.
7. The latest branch CI must complete successfully before merge. A workflow file existing in GitHub is not evidence that the current commit passed.

## Acceptance commands

~~~bash
python -m compileall -q visual.py plugins
PYTHONPATH=plugins/autonomous_development python -m unittest discover -s plugins/autonomous_development -p 'test_*.py' -v
PYTHONPATH=plugins/self_intelligence python -m unittest discover -s plugins/self_intelligence -p 'test_*.py' -v
PYTHONPATH=plugins/knowledge_base python -m unittest discover -s plugins/knowledge_base -p 'test_*.py' -v
python -m unittest discover -s tests -p 'test_*.py' -v
~~~

A release is eligible for owner review only after all required project-specific tests and security checks have real evidence. Hosted CI and release-engine unit tests do not replace target-device and integration testing.
