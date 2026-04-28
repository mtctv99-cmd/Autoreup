# sever Constitution Documents Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Write the three agreed architecture-governance documents for `sever`: the constitution, the review checklist, and the current repo mapping.

**Architecture:** The work is document-first and spec-driven. `constitution.md` is the authoritative architectural law document, `review-checklist.md` operationalizes it into review questions, and `current-repo-mapping.md` compares the existing repo against the constitution using the approved four-level classification.

**Tech Stack:** Markdown, repository code survey, existing design spec in `docs/sever-constitution/2026-04-23-sever-constitution-design.md`

---

## File structure

- Create: `docs/sever-constitution/constitution.md` — canonical architectural constitution for `sever`
- Create: `docs/sever-constitution/review-checklist.md` — daily-use checklist derived from the constitution
- Create: `docs/sever-constitution/current-repo-mapping.md` — assessment of current modules against the constitution
- Reference: `docs/sever-constitution/2026-04-23-sever-constitution-design.md` — approved design spec for these documents

### Task 1: Write the constitution skeleton

**Files:**
- Modify: `docs/sever-constitution/constitution.md`
- Reference: `docs/sever-constitution/2026-04-23-sever-constitution-design.md`
- Test: `docs/sever-constitution/constitution.md`

- [ ] **Step 1: Write the full 10-chapter constitution skeleton**

```markdown
# sever Constitution

## Status

This document is the architectural constitution of `sever`.

It is mandatory by default. Exceptions are allowed only when explicitly justified, documented, and scheduled for follow-up.

## Group 1 — Foundations

### 1. Purpose and scope

**Rule**

`sever` is a stable operational pipeline built around a blackboard-driven workflow model.

**Rationale**

The system exists to keep pipeline execution reliable, observable, and recoverable. Clean structure and autonomy are valuable because they support that operational stability.

**Allowed exceptions**

Exceptions are allowed only when a temporary deviation is required to preserve stability or complete an approved transition.

### 2. Priority order when principles conflict

**Rule**

When principles conflict, evaluate them in this order:

1. Stability
2. Clean structure
3. Operational autonomy

**Rationale**

`sever` is first an operational system, then an architectural system.

**Allowed exceptions**

If a lower-priority principle is temporarily chosen to avoid disproportionate architectural damage, that exception must be documented.

### 3. System taxonomy

**Rule**

The system is divided into four groups:

- business workers
- supervisory workers
- system/runtime workers
- control-plane workers

**Rationale**

Stable systems require explicit role boundaries.

**Allowed exceptions**

Temporary mixed-role components are allowed only during transition and must be marked as exceptions.

### 4. Blackboard philosophy and source-of-truth model

**Rule**

Redis blackboard is the source of truth for runtime/workflow state and operational facts.

**Rationale**

Workers, supervisors, and operators need one consistent runtime truth.

**Allowed exceptions**

Business/profile/config data may live outside blackboard if their authority is explicit and their integration contract is clear.

## Group 2 — Runtime Architecture

### 5. State model and ownership rules

**Rule**

Job, chunk, and segment state are strongly derived from execution facts and have strict ownership.

**Rationale**

Unclear state ownership causes drift and recovery failures.

**Allowed exceptions**

Direct state intervention is allowed only through approved operational policy or documented exceptions.

### 6. Worker model

**Rule**

Business workers are queue-driven, narrow, and limited to business execution plus contract-compliant state/fact writes.

**Rationale**

Workers stay understandable and replaceable only when their scope remains narrow.

**Allowed exceptions**

Stage-local compatibility glue is allowed only when isolated and documented.

### 7. Control-plane and supervisory model

**Rule**

Supervisory workers are policy-driven blackboard scanners. Control-plane workers synchronize desired state to actual state and apply system-level operational policy.

**Rationale**

Exceptional flow and runtime coordination must not leak into business workers.

**Allowed exceptions**

Emergency intervention paths are allowed only when tied to explicit authority and audit.

## Group 3 — System Boundaries

### 8. Configuration model

**Rule**

Configuration is divided into system config, runtime control config, and business/profile config.

**Rationale**

Configuration must stay unified without collapsing unlike concerns into one uncontrolled blob.

**Allowed exceptions**

Temporary duplicate configuration is allowed only during migration and must have a removal plan.

### 9. API and route model

**Rule**

API routes provide control, query, and manual operational actions. They must not act as business orchestrators.

**Rationale**

API is the operational surface of the blackboard system, not the home of workflow logic.

**Allowed exceptions**

Operational endpoints may trigger approved retry/requeue/cancel/heal actions under contract.

### 10. Architectural anti-drift rules

**Rule**

The primary drift categories are broken state authority, expanded worker responsibility, API orchestration drift, and fragmented configuration.

**Rationale**

These are the failure modes most likely to erode the system over time.

**Allowed exceptions**

Documented exceptions may exist temporarily, but every exception requires follow-up.
```

- [ ] **Step 2: Verify the constitution skeleton exists and is readable**

Run: `python - <<'PY'
from pathlib import Path
p = Path('/media/reup/Data_sv/SVRV/sever/sever/docs/sever-constitution/constitution.md')
text = p.read_text()
assert '# sever Constitution' in text
assert '## Group 1 — Foundations' in text
assert '## Group 2 — Runtime Architecture' in text
assert '## Group 3 — System Boundaries' in text
print('OK constitution skeleton')
PY`
Expected: `OK constitution skeleton`

- [ ] **Step 3: Commit the constitution skeleton**

```bash
git add docs/sever-constitution/constitution.md
git commit -m "docs: add sever constitution skeleton"
```

### Task 2: Expand the constitution into the full agreed law document

**Files:**
- Modify: `docs/sever-constitution/constitution.md`
- Reference: `docs/sever-constitution/2026-04-23-sever-constitution-design.md`
- Test: `docs/sever-constitution/constitution.md`

- [ ] **Step 1: Expand chapter 1 through chapter 4 with approved philosophy**

```markdown
## Group 1 — Foundations

### 1. Purpose and scope

**Rule**

`sever` is a stable operational pipeline. It is designed as a blackboard-driven system where runtime/workflow truth is discoverable, supervisory behavior is explicit, and operational recovery is a first-class concern.

**Rationale**

The project is not a generic application shell. It is a runtime system whose architecture exists to make pipeline behavior stable, observable, and governable.

**Allowed exceptions**

A temporary deviation is allowed only when it protects operational continuity or enables a bounded transition toward the target architecture.

### 2. Priority order when principles conflict

**Rule**

Evaluate architectural trade-offs in this order:

1. Stability
2. Clean structure
3. Operational autonomy

Do not treat this order as a license to accumulate permanent structural debt in the name of short-term stability.

**Rationale**

Stability is the primary purpose of the system, but clean structure is what keeps stability sustainable.

**Allowed exceptions**

A lower-priority choice may be preferred only when the higher-priority alternative would create disproportionate long-term instability or architectural damage. That judgment must be recorded as an explicit exception.

### 3. System taxonomy

**Rule**

The repo must classify runtime components into four groups:

- **business workers** — perform stage business logic
- **supervisory workers** — observe, diagnose, recover, and heal according to policy
- **system/runtime workers** — provide runtime support behavior not equivalent to business execution
- **control-plane workers** — reconcile desired operational state to actual runtime state

`Reconciler` belongs to the control-plane group.

**Rationale**

A stable runtime requires role separation. Mixed-purpose components create authority confusion and state drift.

**Allowed exceptions**

During migration, a component may temporarily span two groups only if the overlap is explicitly documented and scheduled for removal.

### 4. Blackboard philosophy and source-of-truth model

**Rule**

Redis blackboard is the source of truth for runtime/workflow state and operational facts.

Blackboard includes, at minimum:

- workflow state for job/chunk/segment execution
- queue/inflight/runtime coordination facts
- worker/runtime activity facts
- operational audit-worthy facts such as recovery and diagnosis outcomes

Business/profile/config data may live outside blackboard, but only under explicit ownership and with clear contracts into runtime behavior.

**Rationale**

The system must have one operational truth that all runtime actors can observe consistently.

**Allowed exceptions**

A temporary out-of-band runtime fact store is allowed only during migration or compatibility bridging and must be documented as an exception.
```

- [ ] **Step 2: Expand chapter 5 through chapter 7 with the full runtime architecture rules**

```markdown
## Group 2 — Runtime Architecture

### 5. State model and ownership rules

**Rule**

`sever` state is organized across three workflow scopes:

- **job**
- **chunk**
- **segment**

The architecture distinguishes at least these state categories:

- workflow/stage state
- runtime execution state
- queue/inflight coordination state
- desired control state
- operational fact records

State ownership is strict. Every state category must have a primary owner. Other actors may influence that state only through approved control actions or documented exception paths.

Job/chunk/segment state is strongly derived from execution facts. State must not be treated as an arbitrary flag field that any layer may set ad hoc.

**Rationale**

Strong derivation and strict ownership are necessary for correctness, recovery, and operator trust.

**Allowed exceptions**

Direct state intervention is allowed only for approved operational actions such as recovery, reconcile, heal, or manual override under audit.

### 6. Worker model

**Rule**

Business workers are queue-driven and narrow. A business worker may:

- receive work
- execute its own stage business logic
- write execution facts and contract-approved state updates
- emit next work for normal happy-path continuation

A business worker must not become a general orchestrator, system query layer, control-plane component, or broad configuration authority.

**Rationale**

Business workers remain stable and replaceable only when they stay limited to business execution.

**Allowed exceptions**

A temporary compatibility bridge inside a worker is allowed only when tightly scoped to the stage and explicitly documented.

### 7. Control-plane and supervisory model

**Rule**

Supervisory workers are blackboard-scan and policy-driven. Their behavior must be governed by explicit policy rather than opportunistic heuristics.

The supervisory taxonomy includes:

- **Observer** — observes runtime state and emits diagnosis/alerts/facts according to policy
- **Recovery** — executes retry, rollback, or terminal recovery actions according to policy
- **Healing** — applies approved interventions intended to restore runtime health or consistency

Control-plane workers reconcile desired operational state to actual runtime state and apply system-level operational policy.

Exceptional flow is not owned by business workers. Retry, reconcile, recovery, and heal logic belong to supervisory or control-plane responsibilities.

**Rationale**

Stable exceptional handling requires dedicated authority and explicit boundaries.

**Allowed exceptions**

Emergency operational actions may bypass the normal path only when their authority, scope, and audit record are explicit.
```

- [ ] **Step 3: Expand chapter 8 through chapter 10 plus exception recording rules**

```markdown
## Group 3 — System Boundaries

### 8. Configuration model

**Rule**

Configuration is divided into three classes:

- **system config**
- **runtime control config**
- **business/profile config**

All three may change while the system is running, but their activation behavior must follow safety policy. The default rule is:

- apply immediately if safe
- otherwise apply only to new work

Each configuration class must define:

- ownership
- validation authority
- activation policy
- audit requirements
- rollback expectations

**Rationale**

Unified configuration does not mean identical lifecycle. Different configuration classes must be governed differently without fragmenting authority.

**Allowed exceptions**

Temporary duplicate config paths are allowed only during migration and must include a removal plan.

### 9. API and route model

**Rule**

API routes are the control, query, and manual operational-action surface of the system.

API may support actions such as:

- retry
- requeue
- cancel
- manual heal
- manual operational overrides that are explicitly contract-approved

API must not act as a business orchestrator. It must not own workflow progression logic that belongs to workers, supervisory workers, or control-plane policy.

**Rationale**

The API should expose the system, not become the runtime brain of the system.

**Allowed exceptions**

Operational endpoints may trigger approved system actions as long as the action path remains explicit, auditable, and consistent with runtime ownership rules.

### 10. Architectural anti-drift rules

**Rule**

The primary drift categories are:

1. broken state authority
2. expanded worker responsibility
3. API drift into orchestration
4. fragmented configuration

All significant changes must be reviewed against these drift categories.

Every approved exception must include:

- a note near the code
- a constitution exception record
- a follow-up item to remove or narrow the exception later

**Rationale**

Drift happens gradually. The architecture needs named failure modes so changes can be evaluated consistently.

**Allowed exceptions**

No silent exceptions are allowed.
```

- [ ] **Step 4: Run a structural validation pass on the completed constitution**

Run: `python - <<'PY'
from pathlib import Path
text = Path('/media/reup/Data_sv/SVRV/sever/sever/docs/sever-constitution/constitution.md').read_text()
required = [
    '### 1. Purpose and scope',
    '### 5. State model and ownership rules',
    '### 10. Architectural anti-drift rules',
    '**Rule**',
    '**Rationale**',
    '**Allowed exceptions**',
    'business workers',
    'supervisory workers',
    'control-plane workers',
]
missing = [item for item in required if item not in text]
assert not missing, missing
print('OK constitution complete')
PY`
Expected: `OK constitution complete`

- [ ] **Step 5: Commit the completed constitution**

```bash
git add docs/sever-constitution/constitution.md
git commit -m "docs: write sever constitution"
```

### Task 3: Write the review checklist companion

**Files:**
- Modify: `docs/sever-constitution/review-checklist.md`
- Reference: `docs/sever-constitution/constitution.md`
- Test: `docs/sever-constitution/review-checklist.md`

- [ ] **Step 1: Write the review checklist file with grouped review questions**

```markdown
# sever Review Checklist

Use this checklist when reviewing any architectural or implementation change against the `sever` constitution.

## 1. State authority

- [ ] Does this change preserve strict state ownership?
- [ ] Does it avoid ad hoc direct writes to workflow/runtime state?
- [ ] Does job/chunk/segment state still derive from execution facts rather than arbitrary flag-setting?
- [ ] If a manual or supervisory intervention writes state, is that intervention explicit and auditable?

## 2. Worker boundary

- [ ] Does this change keep business workers narrow?
- [ ] Is the worker still limited to receiving work, executing stage logic, writing contract-approved facts/state, and emitting happy-path next work?
- [ ] Does the worker avoid turning into an orchestrator, query layer, or control-plane component?

## 3. Supervisory and control-plane behavior

- [ ] Is supervisory behavior policy-driven rather than opportunistic?
- [ ] Does exceptional flow still belong to supervisory/control-plane responsibilities instead of leaking into business workers?
- [ ] Are recovery/heal/reconcile behaviors consistent with explicit authority and scope?

## 4. Configuration integrity

- [ ] Does this change preserve the three configuration classes?
- [ ] Does it avoid introducing scattered defaults or parallel config authorities?
- [ ] Is activation behavior clear: immediate when safe, otherwise only for new work?
- [ ] Is config validation and audit responsibility explicit?

## 5. API and route boundary

- [ ] Does the API remain a control/query/manual-operational surface?
- [ ] Does the change avoid making routes into business orchestrators?
- [ ] If a route triggers an operational action, is the action explicit, contract-approved, and auditable?

## 6. Blackboard philosophy

- [ ] Does this change preserve blackboard as runtime/workflow truth?
- [ ] Are operational facts recorded where runtime actors can discover them consistently?
- [ ] If some data lives outside blackboard, is its authority explicit and its contract into runtime behavior clear?

## 7. Exceptions and anti-drift

- [ ] Does the change introduce any exception to the constitution?
- [ ] If yes, is the exception noted near the code?
- [ ] If yes, is the exception recorded in constitution governance material?
- [ ] If yes, is there a follow-up plan to remove or narrow it?
- [ ] Does the change worsen any primary drift category: state authority, worker expansion, API orchestration drift, or config fragmentation?
```

- [ ] **Step 2: Validate checklist coverage against the constitution themes**

Run: `python - <<'PY'
from pathlib import Path
text = Path('/media/reup/Data_sv/SVRV/sever/sever/docs/sever-constitution/review-checklist.md').read_text()
required = [
    '## 1. State authority',
    '## 2. Worker boundary',
    '## 3. Supervisory and control-plane behavior',
    '## 4. Configuration integrity',
    '## 5. API and route boundary',
    '## 6. Blackboard philosophy',
    '## 7. Exceptions and anti-drift',
]
missing = [item for item in required if item not in text]
assert not missing, missing
print('OK review checklist complete')
PY`
Expected: `OK review checklist complete`

- [ ] **Step 3: Commit the review checklist**

```bash
git add docs/sever-constitution/review-checklist.md
git commit -m "docs: add sever review checklist"
```

### Task 4: Write the current repo mapping document

**Files:**
- Modify: `docs/sever-constitution/current-repo-mapping.md`
- Reference: `docs/sever-constitution/constitution.md`
- Reference: `docs/sever-constitution/2026-04-23-sever-constitution-design.md`
- Test: `docs/sever-constitution/current-repo-mapping.md`

- [ ] **Step 1: Write the repo mapping header and rating legend**

```markdown
# sever Current Repo Mapping

This document maps the current codebase against the `sever` constitution.

## Rating scale

- **đúng** — aligned with the constitution in its current form
- **cần siết** — basically aligned, but needs tighter boundaries or clearer enforcement
- **cần refactor** — structurally workable, but should be reshaped to fit the constitution
- **lệch kiến trúc** — materially conflicts with the constitution and should be treated as architectural drift
```

- [ ] **Step 2: Add the module-by-module mapping for core system areas**

```markdown
## Module mapping

### `runtime.py`
- Rating: **cần siết**
- Why: Entry modes are clean, but runtime defaults still live in the entrypoint.

### `api/`
- Rating: **cần refactor**
- Why: API is evolving into a control/query surface, but route handlers still assemble too much runtime/query logic directly.

### `control/`
- Rating: **đúng**
- Why: Registry, runtime management, and reconcile concepts are already explicit and aligned with the constitution's control-plane direction.

### `core/`
- Rating: **đúng**
- Why: This is the strongest constitutional region: contracts, state transitions, worker base, blackboard logic, and runtime primitives are already present.

### `startup/`
- Rating: **đúng**
- Why: Startup sanitize/resume behavior matches the stability-first operating model.

### `recovery/`
- Rating: **cần siết**
- Why: Recovery is architecturally aligned, but its correctness still depends on stricter enforcement of state ownership elsewhere.

### `observer/`
- Rating: **cần siết**
- Why: Observer already has a good read-only posture, but its role boundaries and outputs need tighter constitutional expression.
```

- [ ] **Step 3: Add the remaining module mapping including the biggest drift areas**

```markdown
### `services/`
- Rating: **cần refactor**
- Why: Settings helpers exist, but configuration authority is not yet fully unified.

### `config/`
- Rating: **cần siết**
- Why: This area is directionally useful but not yet the single clear configuration authority.

### `adapters.py`
- Rating: **lệch kiến trúc**
- Why: It is currently a broad bridge point that can pull legacy/external responsibilities across architectural boundaries.

### `tests/`
- Rating: **cần siết**
- Why: Behavioral tests are strong, but constitutional invariant tests are still thin.

### Stage worker implementations
- Rating: **cần refactor**
- Why: The design direction is correct, but several workers still combine business execution with storage, query, or adapter glue concerns.
```

- [ ] **Step 4: Add the priority-fix summary section**

```markdown
## Priority correction areas

1. Tighten state authority so workflow/runtime state is not bypassed casually.
2. Narrow business workers back to business execution plus contract-compliant state/fact writes.
3. Keep API/routes from becoming runtime orchestrators.
4. Unify configuration authority across runtime, API, worker, and recovery code.
5. Contain legacy/external bridges behind narrower adapter boundaries.
```

- [ ] **Step 5: Validate the mapping document contains all expected module areas**

Run: `python - <<'PY'
from pathlib import Path
text = Path('/media/reup/Data_sv/SVRV/sever/sever/docs/sever-constitution/current-repo-mapping.md').read_text()
required = [
    '## Rating scale',
    '### `runtime.py`',
    '### `api/`',
    '### `control/`',
    '### `core/`',
    '### `startup/`',
    '### `recovery/`',
    '### `observer/`',
    '### `services/`',
    '### `config/`',
    '### `adapters.py`',
    '### `tests/`',
    '## Priority correction areas',
]
missing = [item for item in required if item not in text]
assert not missing, missing
print('OK repo mapping complete')
PY`
Expected: `OK repo mapping complete`

- [ ] **Step 6: Commit the repo mapping**

```bash
git add docs/sever-constitution/current-repo-mapping.md
git commit -m "docs: map current repo against sever constitution"
```

### Task 5: Run the final document consistency pass

**Files:**
- Modify: `docs/sever-constitution/constitution.md`
- Modify: `docs/sever-constitution/review-checklist.md`
- Modify: `docs/sever-constitution/current-repo-mapping.md`
- Test: `docs/sever-constitution/constitution.md`
- Test: `docs/sever-constitution/review-checklist.md`
- Test: `docs/sever-constitution/current-repo-mapping.md`

- [ ] **Step 1: Run a cross-document consistency check**

Run: `python - <<'PY'
from pathlib import Path
base = Path('/media/reup/Data_sv/SVRV/sever/sever/docs/sever-constitution')
constitution = (base / 'constitution.md').read_text()
checklist = (base / 'review-checklist.md').read_text()
mapping = (base / 'current-repo-mapping.md').read_text()
assert 'stable operational pipeline' in constitution
assert 'State authority' in checklist
assert 'lệch kiến trúc' in mapping
assert 'API' in constitution and 'API' in checklist and 'api/' in mapping
assert 'configuration' in constitution.lower() and 'Configuration' in checklist and 'config/' in mapping
print('OK cross-document consistency')
PY`
Expected: `OK cross-document consistency`

- [ ] **Step 2: Read the three docs and fix wording drift if needed**

```markdown
Check for these issues and fix inline if found:
- constitution rule says one thing but checklist tests another
- repo mapping grades a module for a criterion not defined by constitution
- terminology differs across files (for example: supervisory vs supervisor, control-plane vs control plane)
- the repo mapping drifts into implementation planning instead of assessment
```

- [ ] **Step 3: Commit the final consistency pass**

```bash
git add docs/sever-constitution/constitution.md docs/sever-constitution/review-checklist.md docs/sever-constitution/current-repo-mapping.md
git commit -m "docs: finalize sever constitution document set"
```

## Self-review

### Spec coverage

- Constitution document path, role, and 10-chapter 3-group structure are covered in Tasks 1 and 2.
- Review checklist companion is covered in Task 3.
- Current repo mapping companion and four-level classification are covered in Task 4.
- Exception recording model is reflected in Task 2 chapter 10 and Task 3 checklist.
- The current repo mapping stays focused on repo assessment rather than code changes in Task 4.

### Placeholder scan

- No `TODO`, `TBD`, or deferred placeholders remain.
- Every file has explicit path references.
- Every document-writing step includes concrete markdown content.
- Every verification step has an exact command and expected output.

### Type consistency

- Document names are consistent across all tasks:
  - `constitution.md`
  - `review-checklist.md`
  - `current-repo-mapping.md`
- Rating scale terminology is consistent:
  - `đúng`
  - `cần siết`
  - `cần refactor`
  - `lệch kiến trúc`
- Worker/control-plane terminology is consistent with the approved design.
