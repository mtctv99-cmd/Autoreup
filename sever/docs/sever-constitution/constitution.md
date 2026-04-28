# sever Constitution

## Status

This document is the architectural constitution of `sever`.

It is mandatory by default. Exceptions are allowed only when explicitly justified, documented, and scheduled for follow-up.

## Group 1 — Foundations

### 1. Purpose and scope

**Rule**

`sever` is a stable operational pipeline. It is designed as a blackboard-driven system where runtime and workflow truth is discoverable, supervisory behavior is explicit, and operational recovery is a first-class concern.

**Rationale**

The system exists to keep pipeline execution stable, observable, recoverable, and governable. Clean structure and autonomy matter because they make that operational stability sustainable.

**Allowed exceptions**

A temporary deviation is allowed only when it protects operational continuity or enables a bounded transition toward the target architecture.

### 2. Priority order when principles conflict

**Rule**

Architectural trade-offs must be evaluated in this order:

1. Stability
2. Clean structure
3. Operational autonomy

This priority order must not be used as a blanket excuse to accumulate permanent structural debt in the name of short-term stability.

**Rationale**

`sever` is first an operational system. At the same time, clean structure is what keeps operational stability from decaying into long-term fragility.

**Allowed exceptions**

A lower-priority choice may be accepted only when the higher-priority alternative would create disproportionate long-term instability or architectural damage. That decision must be documented as an explicit exception.

### 3. System taxonomy

**Rule**

The system is divided into four groups:

- **business workers** — execute stage business logic
- **supervisory workers** — observe, diagnose, recover, and heal according to policy
- **system/runtime workers** — provide runtime support behavior not equivalent to business execution
- **control-plane workers** — reconcile desired operational state to actual runtime state and apply system-level operational policy

`Reconciler` belongs to the control-plane group.

**Rationale**

A stable runtime requires explicit role separation. Mixed-purpose components create authority confusion, unclear ownership, and state drift.

**Allowed exceptions**

During migration, a component may temporarily span two groups only if the overlap is explicitly documented and scheduled for removal.

### 4. Blackboard philosophy and source-of-truth model

**Rule**

Redis blackboard is the source of truth for runtime and workflow state, and for operational facts required to understand and govern the pipeline.

Blackboard includes, at minimum:

- workflow state for job, chunk, and segment execution
- queue, inflight, and runtime coordination facts
- worker and runtime activity facts
- operationally relevant facts such as diagnosis, recovery results, and intervention outcomes

Business, profile, and configuration data may live outside blackboard, but only under explicit ownership and with clear contracts into runtime behavior.

**Rationale**

Workers, supervisors, operators, and control-plane processes need one consistent operational truth. Without that, stability and recovery become guesswork.

**Allowed exceptions**

A temporary out-of-band runtime fact store is allowed only during migration or compatibility bridging and must be documented as an exception.

## Group 2 — Runtime Architecture

### 5. State model and ownership rules

**Rule**

`sever` state is organized across three workflow scopes:

- **job**
- **chunk**
- **segment**

The architecture distinguishes at least these state categories:

- workflow or stage state
- runtime execution state
- queue and inflight coordination state
- desired control state
- operational fact records

Each state category must have a primary owner. Other actors may influence that state only through approved control actions or documented exception paths.

Job, chunk, and segment state must derive strongly from execution facts. State must not be treated as a freely mutable flag field that any layer can set ad hoc.

Transition rules must be explicit. Normal progression, interruption, retry, rollback, reconcile, and heal behaviors must respect state ownership and derivation rather than bypass them.

**Rationale**

Strong derivation and strict ownership are necessary for correctness, recovery, and operator trust. If many layers can write the same state directly, the system becomes operationally ambiguous.

**Allowed exceptions**

Direct state intervention is allowed only for approved operational actions such as recovery, reconcile, heal, or manual override under audit.

### 6. Worker model

**Rule**

Business workers are queue-driven and narrow. A business worker may:

- receive work
- execute its own stage business logic
- write execution facts and contract-approved state updates
- emit next work for normal happy-path continuation

A business worker must not become a general orchestrator, query layer, control-plane component, or broad configuration authority.

Business workers exist to perform stage work, not to govern the system.

**Rationale**

Business workers remain understandable, testable, and replaceable only when they stay limited to business execution. Expanding workers into orchestration or policy centers is one of the fastest paths to architecture drift.

**Allowed exceptions**

A temporary compatibility bridge inside a worker is allowed only when it is tightly scoped to that stage and explicitly documented.

### 7. Control-plane and supervisory model

**Rule**

Supervisory workers are blackboard-scan and policy-driven. Their actions must be governed by explicit policy rather than opportunistic heuristics.

The supervisory taxonomy includes:

- **Observer** — observes runtime state and emits diagnosis, alerts, or facts according to policy
- **Recovery** — executes retry, rollback, or terminal recovery actions according to policy
- **Healing** — applies approved interventions intended to restore runtime health or consistency

Control-plane workers reconcile desired operational state to actual runtime state and apply system-level operational policy.

Exceptional flow is not owned by business workers. Retry, reconcile, recovery, and heal logic belong to supervisory or control-plane responsibilities.

Supervisory authority is strong, but not arbitrary. Scope, authority, audit, and intervention type must all be explicit.

**Rationale**

Stable exceptional handling requires dedicated authority and explicit boundaries. When recovery logic leaks into business workers, the whole system becomes harder to reason about and harder to control.

**Allowed exceptions**

Emergency operational actions may bypass the normal path only when their authority, scope, and audit record are explicit.

## Group 3 — System Boundaries

### 8. Configuration model

**Rule**

Configuration is divided into three classes:

- **system config**
- **runtime control config**
- **business/profile config**

All three may change while the system is running, but their activation behavior must follow safety policy.

Default activation rule:

- apply immediately if safe
- otherwise apply only to new work

Each configuration class must define:

- ownership
- validation authority
- activation policy
- audit requirements
- rollback expectations

Configuration must remain unified in authority even when concerns differ in lifecycle.

**Rationale**

Unified configuration does not mean forcing every setting into the same lifecycle. Different configuration classes need different activation rules, but they still require a coherent authority model.

**Allowed exceptions**

Temporary duplicate configuration paths are allowed only during migration and must include a removal plan.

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

The API should expose the system, not become the runtime brain of the system. If routes become workflow orchestrators, the architecture loses its blackboard-driven operational model.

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

No silent exceptions are allowed.

**Rationale**

Architecture drift happens gradually. The system needs named failure modes so changes can be evaluated consistently instead of by intuition.

**Allowed exceptions**

Documented exceptions may exist temporarily, but they must never become permanent silent architecture drift.
