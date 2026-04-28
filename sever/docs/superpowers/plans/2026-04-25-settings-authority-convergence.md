# Settings Authority Convergence Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `config/activation.py` the single activation/history/rollback authority for business/profile settings while `config/runtime_settings.py` becomes the read/validate/resolve facade.

**Architecture:** Preserve three config authorities: system config in `config/static.py`, runtime-control config in `control/reconciler.py`, and business/profile settings through `runtime_settings` facade backed by `activation`. This slice does not add API endpoints or frontend/worker cleanup; it removes the duplicate runtime-settings activation persistence path and adds evidence tests.

**Tech Stack:** Python, dataclasses, pathlib/json persistence, pytest, pytest-asyncio.

---

## File structure

- Modify: `config/activation.py`
  - Own generic config activation records, active metadata, bounded history, rollback, checksum/version metadata, and audit logging.
- Modify: `config/runtime_settings.py`
  - Remove private activation persistence/history functions and route business-profile activation through `config.activation`.
  - Keep existing public runtime settings readers compatible.
- Modify: `tests/test_runtime_settings.py`
  - Replace old runtime-settings-specific activation path expectations with generic activation authority expectations.
- Modify: `tests/test_config_architecture.py`
  - Guard against duplicate runtime-settings activation persistence helpers returning.
- Modify: `docs/sever-constitution/sever-v2-completion-checklist.md`
  - Add progress evidence after tests pass.

---

### Task 1: Add generic activation metadata fields

**Files:**
- Modify: `config/activation.py`
- Test: `tests/test_runtime_settings.py`

- [ ] **Step 1: Write failing test for business settings activation record shape**

Append this test near the current runtime-settings activation tests in `tests/test_runtime_settings.py`:

```python
@pytest.mark.asyncio
async def test_runtime_settings_activation_uses_generic_activation_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    history_path = tmp_path / "config_history.json"
    active_path = tmp_path / "config_active.json"
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"p1": {}}}))

    await get_runtime_settings()

    history = json.loads(history_path.read_text())
    [entry] = history["entries"]
    assert entry["config_class"] == "business_profile"
    assert entry["source"] == "defaults+env"
    assert entry["schema_version"] == 1
    assert entry["checksum"].startswith("sha256:")
    assert entry["actor"] == "runtime_settings"
    assert entry["reason"] == "runtime_settings_activated"
    assert entry["snapshot"]["profiles"] == {"p1": {}}

    active = json.loads(active_path.read_text())
    assert active["business_profile"]["version_id"] == entry["version_id"]
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
pytest tests/test_runtime_settings.py::test_runtime_settings_activation_uses_generic_activation_record -q
```

Expected: FAIL because `SEVER_CONFIG_HISTORY` / `SEVER_CONFIG_ACTIVE` are not supported and activation entries do not include schema/checksum/actor/reason.

- [ ] **Step 3: Implement generic activation paths and metadata**

In `config/activation.py`, update path helpers and record shape:

```python
import hashlib


def get_config_history_path() -> Path:
    raw_path = os.getenv("SEVER_CONFIG_HISTORY")
    if raw_path:
        return Path(raw_path)
    return _CONFIG_HISTORY_PATH


def get_config_active_path() -> Path:
    raw_path = os.getenv("SEVER_CONFIG_ACTIVE")
    if raw_path:
        return Path(raw_path)
    return _CONFIG_ACTIVE_PATH


def _snapshot_checksum(snapshot: dict[str, Any]) -> str:
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(payload.encode()).hexdigest()}"
```

Change `ConfigActivationRecord` to include fields:

```python
@dataclass(frozen=True)
class ConfigActivationRecord:
    version_id: str
    activated_at: float
    config_class: str
    source: str
    snapshot: dict[str, Any]
    schema_version: int = 1
    checksum: str = ""
    actor: str = "unknown"
    reason: str = "not specified"
```

Update `_load_history()` entry construction with safe defaults:

```python
ConfigActivationRecord(
    version_id=e["version_id"],
    activated_at=e["activated_at"],
    config_class=e["config_class"],
    source=e["source"],
    snapshot=e["snapshot"],
    schema_version=e.get("schema_version", 1),
    checksum=e.get("checksum", _snapshot_checksum(e["snapshot"])),
    actor=e.get("actor", "unknown"),
    reason=e.get("reason", "not specified"),
)
```

Update `_save_history()` to write all fields. Update `_load_history()`, `_save_history()`, `_load_active()`, and `_save_active()` to call `get_config_history_path()` / `get_config_active_path()`.

Update `activate_config(...)` signature:

```python
def activate_config(
    config_class: ConfigClass | str,
    snapshot: dict[str, Any],
    source: str = "unknown",
    *,
    schema_version: int = 1,
    actor: str = "unknown",
    reason: str = "not specified",
) -> ConfigActivationRecord:
```

Build `version_id` using the normalized class and current millisecond timestamp to reduce collisions:

```python
class_name = config_class.value if isinstance(config_class, ConfigClass) else str(config_class)
now = time.time()
version_id = f"{class_name}-{int(now * 1000)}"
record = ConfigActivationRecord(
    version_id=version_id,
    activated_at=now,
    config_class=class_name,
    source=source,
    snapshot=snapshot,
    schema_version=schema_version,
    checksum=_snapshot_checksum(snapshot),
    actor=actor,
    reason=reason,
)
```

Include active metadata:

```python
active[record.config_class] = {
    "version_id": record.version_id,
    "activated_at": record.activated_at,
    "source": record.source,
    "schema_version": record.schema_version,
    "checksum": record.checksum,
    "actor": record.actor,
    "reason": record.reason,
}
```

- [ ] **Step 4: Run test to verify it still fails at runtime settings call site**

Run:

```bash
pytest tests/test_runtime_settings.py::test_runtime_settings_activation_uses_generic_activation_record -q
```

Expected: FAIL because `get_runtime_settings()` still writes its private activation file instead of calling `activate_config(...)`.

- [ ] **Step 5: Route runtime settings activation through generic activation**

In `config/runtime_settings.py`, import:

```python
from sever.config.activation import ConfigActivationRecord, activate_config
```

Change module state to:

```python
_runtime_settings_activation_record: ConfigActivationRecord | None = None
```

Add source formatter:

```python
def _runtime_settings_source_label(file_settings: dict[str, Any], env_settings: dict[str, Any]) -> str:
    return "+".join(_runtime_settings_sources(file_settings, env_settings))
```

In `get_runtime_settings()`, replace the private version increment and `_persist_runtime_settings_activation_record(...)` call with:

```python
global _runtime_settings_activation_record
_runtime_settings_activation_record = activate_config(
    ConfigClass.BUSINESS_PROFILE,
    settings,
    source=_runtime_settings_source_label(file_settings, env_settings),
    schema_version=1,
    actor="runtime_settings",
    reason="runtime_settings_activated",
)
logger.info(
    "runtime settings activated",
    extra={
        "audit_event": "runtime_settings_activated",
        "config_class": _runtime_settings_activation_record.config_class,
        "activation_version": _runtime_settings_activation_record.version_id,
        "sources": list(_runtime_settings_sources(file_settings, env_settings)),
    },
)
```

Do not delete compatibility functions yet; Task 2 handles them with tests.

- [ ] **Step 6: Run test to verify it passes**

Run:

```bash
pytest tests/test_runtime_settings.py::test_runtime_settings_activation_uses_generic_activation_record -q
```

Expected: PASS.

---

### Task 2: Remove duplicate runtime-settings activation persistence path

**Files:**
- Modify: `config/runtime_settings.py`
- Modify: `tests/test_runtime_settings.py`
- Modify: `tests/test_config_architecture.py`

- [ ] **Step 1: Replace old activation tests with generic-history tests**

In `tests/test_runtime_settings.py`, remove or rewrite these old tests:

```python
test_runtime_settings_activation_record_is_persisted
test_runtime_settings_activation_version_continues_from_persisted_record
test_runtime_settings_activation_history_is_persisted_and_bounded
```

Replace with:

```python
@pytest.mark.asyncio
async def test_runtime_settings_activation_history_is_generic_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    history_path = tmp_path / "config_history.json"
    active_path = tmp_path / "config_active.json"
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))

    for index in range(12):
        monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {f"p{index}": {}}}))
        await get_runtime_settings()

    history = json.loads(history_path.read_text())
    assert len(history["entries"]) == 10
    assert history["entries"][0]["snapshot"]["profiles"] == {"p11": {}}
    assert history["entries"][-1]["snapshot"]["profiles"] == {"p2": {}}

    active = json.loads(active_path.read_text())
    assert active["business_profile"]["version_id"] == history["entries"][0]["version_id"]
```

- [ ] **Step 2: Add architecture test against private activation persistence helpers**

Append to `tests/test_config_architecture.py`:

```python
def test_runtime_settings_does_not_own_activation_persistence() -> None:
    runtime_settings_functions = _function_names(CONFIG_DIR / "runtime_settings.py")

    assert "_persist_runtime_settings_activation_record" not in runtime_settings_functions
    assert "_read_runtime_settings_activation_history" not in runtime_settings_functions
    assert "_read_persisted_activation_version" not in runtime_settings_functions
```

- [ ] **Step 3: Run tests to verify failures**

Run:

```bash
pytest tests/test_runtime_settings.py::test_runtime_settings_activation_history_is_generic_and_bounded tests/test_config_architecture.py::test_runtime_settings_does_not_own_activation_persistence -q
```

Expected: config architecture test FAILS until private helpers are removed.

- [ ] **Step 4: Remove private activation persistence from runtime_settings**

In `config/runtime_settings.py`, delete:

```python
_DEFAULT_ACTIVATION_RECORD_PATH
_DEFAULT_ACTIVATION_HISTORY_PATH
_ACTIVATION_HISTORY_LIMIT
RuntimeSettingsActivationRecord
_runtime_settings_activation_version
get_runtime_settings_activation_record_path
get_runtime_settings_activation_history_path
_read_runtime_settings_activation_history
_persist_runtime_settings_activation_record
_read_persisted_activation_version
```

Keep `get_runtime_settings_activation_record()` as compatibility, returning the generic `ConfigActivationRecord | None`.

Update imports to remove unused `Path` if it becomes unused; keep `Path` if `_PROJECT_ROOT`/`_CONFIG_DIR` still use it.

- [ ] **Step 5: Update test imports**

In `tests/test_runtime_settings.py`, remove imports:

```python
get_runtime_settings_activation_history_path,
get_runtime_settings_activation_record_path,
```

Keep:

```python
get_runtime_settings_activation_record,
```

- [ ] **Step 6: Run tests to verify pass**

Run:

```bash
pytest tests/test_runtime_settings.py tests/test_config_architecture.py -q
```

Expected: PASS.

---

### Task 3: Add rollback evidence through generic activation

**Files:**
- Modify: `tests/test_runtime_settings.py`
- Modify: `config/activation.py`

- [ ] **Step 1: Write rollback test**

Append to `tests/test_runtime_settings.py`:

```python
@pytest.mark.asyncio
async def test_business_profile_rollback_reactivates_previous_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from sever.config.activation import rollback_config

    history_path = tmp_path / "config_history.json"
    active_path = tmp_path / "config_active.json"
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(history_path))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(active_path))

    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"first": {}}}))
    await get_runtime_settings()
    monkeypatch.setenv("SEVER_SETTINGS_JSON", json.dumps({"profiles": {"second": {}}}))
    await get_runtime_settings()

    target = rollback_config(ConfigClass.BUSINESS_PROFILE)

    assert target is not None
    assert target.snapshot["profiles"] == {"first": {}}

    history = json.loads(history_path.read_text())
    assert history["entries"][0]["source"].startswith("rollback:")
    assert history["entries"][0]["snapshot"]["profiles"] == {"first": {}}
```

- [ ] **Step 2: Run rollback test to verify current behavior**

Run:

```bash
pytest tests/test_runtime_settings.py::test_business_profile_rollback_reactivates_previous_snapshot -q
```

Expected: May FAIL if rollback chooses the wrong entry because history order and active lookup are inconsistent after metadata changes.

- [ ] **Step 3: Make rollback deterministic**

In `config/activation.py`, ensure `rollback_config(...)` chooses the entry after the current active entry in newest-first history. Preserve target return as the original target snapshot while `activate_config(...)` writes the rollback activation:

```python
current_active = _load_active() or {}
current = current_active.get(class_name, {}).get("version_id")
if target_version_id:
    target = next((e for e in class_entries if e.version_id == target_version_id), None)
else:
    current_index = next((i for i, e in enumerate(class_entries) if e.version_id == current), 0)
    target = class_entries[current_index + 1] if current_index + 1 < len(class_entries) else None
```

If no previous entry exists, return `None` instead of reactivating the current/oldest entry.

When activating rollback, pass metadata:

```python
activate_config(
    config_class,
    target.snapshot,
    f"rollback:{target.version_id}",
    schema_version=target.schema_version,
    actor="rollback",
    reason="config_rollback",
)
```

- [ ] **Step 4: Run rollback test to verify pass**

Run:

```bash
pytest tests/test_runtime_settings.py::test_business_profile_rollback_reactivates_previous_snapshot -q
```

Expected: PASS.

---

### Task 4: Preserve existing runtime settings facade behavior

**Files:**
- Modify: `tests/test_runtime_settings.py`
- Modify: `config/runtime_settings.py` if needed

- [ ] **Step 1: Run existing facade tests**

Run:

```bash
pytest tests/test_runtime_settings.py -k "loads_from_env_json or missing_sections_keep_declared_defaults or helpers_share_single_authority or rejects_invalid" -q
```

Expected: PASS. If failing, the activation refactor changed validation/default behavior and must be fixed before continuing.

- [ ] **Step 2: Fix only compatibility regressions if needed**

If defaults are broken, keep `_DEFAULT_RUNTIME_SETTINGS`, `_DEFAULT_RENDER_PROFILE`, `_deep_merge(...)`, `_load_settings_file(...)`, `_load_env_settings(...)`, `_validate_settings_shape(...)`, and read helpers behavior unchanged.

No new code is required if Step 1 passes.

- [ ] **Step 3: Run runtime settings full test file**

Run:

```bash
pytest tests/test_runtime_settings.py -q
```

Expected: PASS.

---

### Task 5: Update Phase 2 checklist evidence

**Files:**
- Modify: `docs/sever-constitution/sever-v2-completion-checklist.md`

- [ ] **Step 1: Update Settings/config status note**

Under `### 20.1 Settings/config track`, append a status note with the exact passing commands from this slice:

```markdown
- Slice 1 evidence 2026-04-25: `config/activation.py` is now the single activation/history/rollback persistence path for business/profile settings; `config/runtime_settings.py` keeps the compatibility facade without private activation-history persistence. Evidence: `<commands and pass counts>`.
```

- [ ] **Step 2: Tick only completed boxes**

Tick these only if the tests pass:

```markdown
- [x] Decide how `config/runtime_settings.py` and `config/activation.py` converge so activation, version history, rollback, and audit are not split across competing mechanisms.
- [x] Add anti-drift tests proving only approved config modules read environment variables or persist settings state.
```

Do not tick API, frontend, typed-schema, or worker cleanup boxes in this slice.

- [ ] **Step 3: Recount Phase 2 progress**

Run:

```bash
python - <<'PY'
from pathlib import Path
text=Path('docs/sever-constitution/sever-v2-completion-checklist.md').read_text()
phase=text.split('## 20. Phase 2',1)[1]
checked=phase.count('- [x]')+phase.count('- [X]')
unchecked=phase.count('- [ ]')
print(f'phase2 checked={checked} unchecked={unchecked} total={checked+unchecked}')
PY
```

Expected: count increases by exactly 2 from the pre-slice count.

---

## Final verification

Run:

```bash
pytest tests/test_runtime_settings.py tests/test_config_architecture.py -q
```

Expected: PASS.

Then run:

```bash
pytest tests/test_api_architecture.py tests/test_api_v2_routes.py -q
```

Expected: PASS; this slice should not alter API route behavior.

## Commit guidance

Do not commit unless the user explicitly requests it. If committing later, use a new commit, not amend, and include only the files changed by this slice.
