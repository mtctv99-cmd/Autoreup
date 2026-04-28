# sever Constitution Design

Date: 2026-04-23

## Purpose

This spec defines the design for a three-document architecture governance set for `sever`:

1. `docs/sever-constitution/constitution.md`
2. `docs/sever-constitution/review-checklist.md`
3. `docs/sever-constitution/current-repo-mapping.md`

The goal is to establish a stable architectural constitution before further structural work, so the system can evolve without drifting away from its intended philosophy.

## Why this exists

`sever` is intended to be a stable operational pipeline built on a blackboard model. The user wants the system to remain clean by design:

- business workers stay narrow
- runtime/workflow truth lives in the blackboard model
- supervisory and control-plane roles are explicit
- configuration is unified instead of fragmented
- API/routes stay structurally clean
- architectural exceptions are controlled and temporary

This design package exists to turn those principles into enforceable, reviewable rules.

## Deliverables

### 1. Constitution

Path: `docs/sever-constitution/constitution.md`

This is the primary architectural law document for `sever`.

It will be written as a strict ruleset with controlled exceptions. Each chapter will use this structure:

- **Rule**
- **Rationale**
- **Allowed exceptions**

The constitution is mandatory by default. Exceptions are allowed only when explicitly justified.

#### Constitution structure

The constitution will use 10 chapters grouped into 3 sections.

##### Group 1 — Foundations

1. **Purpose and scope**
   - Define `sever` as a stable operational pipeline.
   - State that clean structure and autonomy exist to support stability.

2. **Priority order when principles conflict**
   - Define the project priority order:
     1. Stability
     2. Clean structure
     3. Operational autonomy
   - Explain how conflicts should be evaluated without permanently normalizing architectural debt.

3. **System taxonomy**
   - Define the four system groups:
     - business workers
     - supervisory workers
     - system/runtime workers
     - control-plane workers

4. **Blackboard philosophy and source-of-truth model**
   - Define Redis blackboard as the source of truth for runtime/workflow state.
   - Define operational facts that belong in blackboard.
   - Define that business/profile/config state may have separate authorities, but must connect to the system through clear contracts.

##### Group 2 — Runtime Architecture

5. **State model and ownership rules**
   - Define job/chunk/segment scopes.
   - Define stage state categories, including stage/execution/runtime/queue/control-related state concepts.
   - Define strong ownership rules for who may write which state.
   - Define derivation philosophy: state should derive strongly from execution facts.
   - Define transition philosophy and intervention rules.

6. **Worker model**
   - Define business workers as queue-driven.
   - Define business workers as narrow units that only:
     - receive work
     - execute business logic
     - write execution facts/state through contract
     - emit next work on happy path
   - Explicitly exclude orchestration, broad control logic, and unrelated read-model assembly from business workers.

7. **Control-plane and supervisory model**
   - Define supervisory workers as blackboard-scan and policy-driven.
   - Define control-plane workers as desired-state to actual-state synchronizers plus system-level policy appliers.
   - Define the supervisory/control taxonomy:
     - Observer
     - Recovery
     - Reconciler
     - Healing
   - Define that `Reconciler` belongs to a distinct control-plane role, not business or supervisory.
   - Define how exceptional flow differs from happy path.

##### Group 3 — System Boundaries

8. **Configuration model**
   - Define three configuration classes:
     - system config
     - runtime control config
     - business/profile config
   - Define that all three may change while the system is running, but activation behavior depends on safety policy.
   - Define the default rule: apply immediately when safe, otherwise apply only to new work.

9. **API and route model**
   - Define API as a control, query, and manual operational action surface.
   - Allow manual operational actions such as retry, requeue, cancel, and manual heal under contract.
   - Explicitly prohibit API from becoming a business orchestrator.

10. **Architectural anti-drift rules**
    - Define the four primary drift categories:
      1. broken state authority
      2. expanded worker responsibility
      3. API drift into orchestration
      4. fragmented configuration
    - Define how exceptions must be recorded and followed up.

### 2. Review checklist

Path: `docs/sever-constitution/review-checklist.md`

This is the practical daily-use companion to the constitution.

It will translate the constitution into change-review questions such as:

- Does this change expand worker responsibilities?
- Does this bypass blackboard authority?
- Does this introduce scattered configuration?
- Does this make API/routes act like business orchestrators?
- Does this change violate state ownership or derivation rules?
- Does this introduce an exception without documenting it?

The checklist is meant for engineering review, architectural review, and future agent review.

### 3. Current repo mapping

Path: `docs/sever-constitution/current-repo-mapping.md`

This is the comparison document between the current codebase and the constitution.

It will classify major modules and areas using these four levels:

- **đúng**
- **cần siết**
- **cần refactor**
- **lệch kiến trúc**

The mapping will cover the major code areas around the worker system without treating old worker business logic migration as the current design target.

Expected coverage includes:

- `runtime.py`
- `api/`
- `control/`
- `core/`
- `startup/`
- `recovery/`
- `observer/`
- `services/`
- `config/`
- `adapters.py`
- `tests/`
- stage worker implementations as boundary examples rather than as the immediate rewrite target

## Rule style

The constitution must be written in a strict, architecture-first tone.

It should behave like a project constitution, not a casual overview. It should:

- define allowed structure
- define ownership and boundaries
- define authority rules
- define what exceptions mean
- define how to prevent future drift

It should avoid becoming a generic coding guide.

## Exceptions policy

Exceptions are allowed, but only as controlled exceptions.

Every accepted exception must require:

1. a note near the code
2. an entry in the constitution exception appendix or exception section
3. a follow-up item to remove or narrow the exception later

Exceptions must not become permanent silent architecture drift.

## Audit and observability position

The constitution will define audit as two layered concerns:

- **execution audit** for stage/job/chunk/segment progress
- **operational audit** for retry, rollback, reconcile, heal, override, and similar system actions

The constitution will keep these related but distinct.

## Testing philosophy

The constitution will define testing priorities in this order:

1. behavioral correctness
2. architectural invariants

This means the system must work correctly first, but tests must also be used to prevent architectural drift.

## Design constraints

This design intentionally does **not** require rewriting all business worker logic first.

The near-term purpose is to establish the architectural constitution around the system so future work can be assessed and shaped consistently, including work that leaves old worker business logic temporarily in place.

## Out of scope

This design does not yet include:

- the implementation plan for rewriting code to comply with the constitution
- the full text of the final constitution documents themselves
- the exception appendix entries for current code
- code changes in workers, routes, or services

## Recommended next step after approval

After this design is approved, the next step is to write the three documents:

- `constitution.md`
- `review-checklist.md`
- `current-repo-mapping.md`

Then review those written documents before moving into implementation or compliance work.
