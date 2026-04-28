# sever Review Checklist

Use this checklist when reviewing any architectural or implementation change against the `sever` constitution.

## 1. State authority

- [ ] Does this change preserve strict state ownership?
- [ ] Does it avoid ad hoc direct writes to workflow or runtime state?
- [ ] Does job, chunk, and segment state still derive from execution facts rather than arbitrary flag-setting?
- [ ] If a manual or supervisory intervention writes state, is that intervention explicit and auditable?

## 2. Worker boundary

- [ ] Does this change keep business workers narrow?
- [ ] Is the worker still limited to receiving work, executing stage logic, writing contract-approved facts/state, and emitting happy-path next work?
- [ ] Does the worker avoid turning into an orchestrator, query layer, or control-plane component?

## 3. Supervisory and control-plane behavior

- [ ] Is supervisory behavior policy-driven rather than opportunistic?
- [ ] Does exceptional flow still belong to supervisory or control-plane responsibilities instead of leaking into business workers?
- [ ] Are recovery, heal, and reconcile behaviors consistent with explicit authority and scope?

## 4. Configuration integrity

- [ ] Does this change preserve the three configuration classes?
- [ ] Does it avoid introducing scattered defaults or parallel configuration authorities?
- [ ] Is activation behavior clear: immediate when safe, otherwise only for new work?
- [ ] Is configuration validation and audit responsibility explicit?

## 5. API and route boundary

- [ ] Does the API remain a control, query, and manual-operational surface?
- [ ] Does the change avoid making routes into business orchestrators?
- [ ] If a route triggers an operational action, is the action explicit, contract-approved, and auditable?

## 6. Blackboard philosophy

- [ ] Does this change preserve blackboard as runtime and workflow truth?
- [ ] Are operational facts recorded where runtime actors can discover them consistently?
- [ ] If some data lives outside blackboard, is its authority explicit and its contract into runtime behavior clear?

## 7. Exceptions and anti-drift

- [ ] Does the change introduce any exception to the constitution?
- [ ] If yes, is the exception noted near the code?
- [ ] If yes, is the exception recorded in constitution governance material?
- [ ] If yes, is there a follow-up plan to remove or narrow it?
- [ ] Does the change worsen any primary drift category: state authority, worker expansion, API orchestration drift, or configuration fragmentation?
