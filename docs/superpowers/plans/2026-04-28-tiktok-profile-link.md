# TikTok Profile Link Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Creating a TikTok browser upload profile also creates a linked TikTok TTS account in `tts_pool`, while keeping upload/browser state and TTS session state separate.

**Architecture:** Keep the current `browser_profiles` and `tiktok_accounts` stores separate. Add one small backend helper in the legacy browser profile route that mirrors only TikTok upload-profile creation into `TikTokAccountDB`, then stores the new account id on browser profile config as `tts_profile_id`. Surface that id through profile flattening and the Browser Identity UI so operators can see the link.

**Tech Stack:** Python FastAPI route helpers, SQLite data access in `sever/data/db.py`, pytest async route tests, React/TypeScript Browser Identities UI.

---

## File Structure

- Modify `sever/api/routes/crud.py`
  - Import `TikTokAccountDB`.
  - Add a focused helper that decides whether a browser profile create request should create a TTS account.
  - Call the helper from `create_browser_profile` before saving the browser profile config.
- Modify `sever/api/services/profiles.py`
  - Include `tts_profile_id` in `flatten_browser_profile` and Redis save config copying.
- Modify `sever/tests/test_api_routes.py`
  - Add a route-level test proving TikTok upload creation writes both stores and links them.
- Modify `Fontend/src/pages/BrowserIdentitiesPage.tsx`
  - Add `tts_profile_id` to the browser profile type.
  - Show the linked TTS profile id in the TikTok profile editor and summary card.

No new backend tables are needed. No change to `TikTokTTSEngine` is needed in this pass because it already reads all alive `tts_pool` accounts.

---

### Task 1: Backend mirror creation

**Files:**
- Modify: `sever/api/routes/crud.py:14-30`
- Modify: `sever/api/routes/crud.py:352-394`
- Test: `sever/tests/test_api_routes.py`

- [ ] **Step 1: Write the failing test**

Append this test after `test_legacy_browser_profile_routes_use_runtime_settings_store` in `sever/tests/test_api_routes.py`:

```python
@pytest.mark.asyncio
async def test_tiktok_upload_profile_create_also_creates_linked_tts_account(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("SEVER_CONFIG_HISTORY", str(tmp_path / "history.json"))
    monkeypatch.setenv("SEVER_CONFIG_ACTIVE", str(tmp_path / "active.json"))
    monkeypatch.delenv("SEVER_SETTINGS_JSON", raising=False)

    created_tts_accounts: list[dict] = []

    def fake_add(name: str, data: dict, group_name: str = "tts_pool") -> int:
        created_tts_accounts.append({"name": name, "data": data, "group_name": group_name})
        return 42

    monkeypatch.setattr(crud.TikTokAccountDB, "add", fake_add)

    created = await crud.create_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "sessionid": "sid-123",
            "profile_path": "/profiles/tt-main",
        }
    )
    listed = await crud.list_browser_profiles()
    listed_profile = next(profile for profile in listed["data"]["upload_profiles"] if profile["id"] == "tt-main")

    assert created["data"] == {"id": "tt-main"}
    assert created_tts_accounts == [
        {
            "name": "TikTok Main",
            "data": {"sessionid": "sid-123", "browser_profile_id": "tt-main"},
            "group_name": "tts_pool",
        }
    ]
    assert listed_profile["config"]["tts_profile_id"] == 42
    assert listed_profile["tts_profile_id"] == 42
    assert listed_profile["profile_path"] == "/profiles/tt-main"
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
PYTHONPATH=. pytest sever/tests/test_api_routes.py::test_tiktok_upload_profile_create_also_creates_linked_tts_account -v
```

Expected: FAIL because `crud.TikTokAccountDB` is not imported or no TTS account is created.

- [ ] **Step 3: Import `TikTokAccountDB`**

In `sever/api/routes/crud.py`, change the existing data import near the top from:

```python
from sever.data.db import BilibiliAccountDB
```

to:

```python
from sever.data.db import BilibiliAccountDB, TikTokAccountDB
```

- [ ] **Step 4: Add the TikTok mirror helper**

In `sever/api/routes/crud.py`, add this helper directly after `_browser_profile_config`:

```python
def _create_linked_tiktok_tts_account(profile_id: str, request: dict) -> int | None:
    if str(request.get("platform") or "").lower() != "tiktok":
        return None
    if (request.get("type") or "upload") != "upload":
        return None
    if request.get("tts_profile_id") is not None:
        return request["tts_profile_id"]

    session_id = request.get("sessionid") or request.get("session_id")
    data = {"browser_profile_id": profile_id}
    if session_id:
        data["sessionid"] = session_id

    return TikTokAccountDB.add(
        request.get("name") or request.get("channel_name") or profile_id,
        data,
        group_name="tts_pool",
    )
```

- [ ] **Step 5: Link the helper into `create_browser_profile`**

Replace the current `create_browser_profile` body in `sever/api/routes/crud.py` with:

```python
async def create_browser_profile(request: dict) -> dict:
    profile_id = request.get("id") or str(uuid.uuid4())[:8]
    profile_config = _browser_profile_config(
        {"profile_path": _default_browser_profile_path(profile_id), **request}
    )
    tts_profile_id = _create_linked_tiktok_tts_account(profile_id, request)
    if tts_profile_id is not None:
        profile_config["tts_profile_id"] = tts_profile_id

    profile = {
        "id": profile_id,
        "name": request.get("name") or request.get("channel_name") or profile_id,
        "platform": request.get("platform"),
        "type": request.get("type") or "upload",
        "config": profile_config,
    }
    _admin_config_service().save_browser_profile(profile)
    return _envelope(data={"id": profile_id}, message="Browser profile created")
```

- [ ] **Step 6: Run the new backend test**

Run:

```bash
PYTHONPATH=. pytest sever/tests/test_api_routes.py::test_tiktok_upload_profile_create_also_creates_linked_tts_account -v
```

Expected: PASS.

- [ ] **Step 7: Run the existing browser profile route test**

Run:

```bash
PYTHONPATH=. pytest sever/tests/test_api_routes.py::test_legacy_browser_profile_routes_use_runtime_settings_store -v
```

Expected: PASS.

---

### Task 2: Surface `tts_profile_id` through profile normalization

**Files:**
- Modify: `sever/api/services/profiles.py:11-30`
- Modify: `sever/api/services/profiles.py:100-111`
- Test: `sever/tests/test_frontend_alignment.py`

- [ ] **Step 1: Write the failing test**

Append this test to `sever/tests/test_frontend_alignment.py`:

```python
def test_flatten_browser_profile_exposes_tiktok_tts_profile_link() -> None:
    profile = flatten_browser_profile(
        {
            "id": "tt-main",
            "name": "TikTok Main",
            "platform": "tiktok",
            "type": "upload",
            "config": {"tts_profile_id": 42, "profile_path": "/profiles/tt-main"},
        }
    )

    assert profile["tts_profile_id"] == 42
    assert profile["profile_path"] == "/profiles/tt-main"
```

- [ ] **Step 2: Run test to verify it fails**

Run:

```bash
PYTHONPATH=. pytest sever/tests/test_frontend_alignment.py::test_flatten_browser_profile_exposes_tiktok_tts_profile_link -v
```

Expected: FAIL because `tts_profile_id` is not flattened yet.

- [ ] **Step 3: Add `tts_profile_id` to flattened output**

In `sever/api/services/profiles.py`, add this key inside the `flattened.update({...})` mapping after `page_target`:

```python
            "tts_profile_id": profile.get("tts_profile_id") or config.get("tts_profile_id"),
```

The end of the mapping should read:

```python
            "facebook_mode": profile.get("facebook_mode") or config.get("facebook_mode") or "placeholder",
            "page_target": profile.get("page_target") or config.get("page_target"),
            "tts_profile_id": profile.get("tts_profile_id") or config.get("tts_profile_id"),
        }
```

- [ ] **Step 4: Preserve `tts_profile_id` when saving Redis profiles**

In `sever/api/services/profiles.py`, add `"tts_profile_id",` to the tuple in `ProfileService.save_browser_profile`:

```python
        for key in (
            "channel_name",
            "path",
            "profile_path",
            "schedule",
            "upload_window",
            "privacy",
            "tiktok_mode",
            "facebook_mode",
            "page_target",
            "tts_profile_id",
        ):
```

- [ ] **Step 5: Run normalization tests**

Run:

```bash
PYTHONPATH=. pytest sever/tests/test_frontend_alignment.py::test_flatten_browser_profile_exposes_tiktok_tts_profile_link sever/tests/test_frontend_alignment.py::test_flatten_browser_profile_exposes_upload_target_fields -v
```

Expected: PASS.

---

### Task 3: Show the TikTok TTS link in the UI

**Files:**
- Modify: `Fontend/src/pages/BrowserIdentitiesPage.tsx:25-40`
- Modify: `Fontend/src/pages/BrowserIdentitiesPage.tsx:336-362`
- Modify: `Fontend/src/pages/BrowserIdentitiesPage.tsx:646-660`
- Test: `Fontend/src/__tests__/ux-copy.test.tsx`

- [ ] **Step 1: Add a frontend test expectation**

In `Fontend/src/__tests__/ux-copy.test.tsx`, find the mock response for `/api/profiles/browser` and include a TikTok upload profile with `tts_profile_id: 42` if the test currently returns an empty profile list for `BrowserIdentitiesPage`. Add this assertion to the Browser Identities test:

```tsx
expect(await screen.findByText(/TTS #42/i)).toBeInTheDocument();
```

If the existing test only renders the list page, use this mock profile shape:

```tsx
{
  id: 'tt-main',
  name: 'TikTok Main',
  platform: 'tiktok',
  type: 'upload',
  health: 'healthy',
  tts_profile_id: 42,
  schedule: {
    mode: 'weekly',
    times: ['10:00', '18:00'],
    days: ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
    max_per_day: 2,
  },
}
```

- [ ] **Step 2: Run frontend test to verify it fails**

Run from `Fontend/`:

```bash
npm test -- src/__tests__/ux-copy.test.tsx --runInBand
```

Expected: FAIL because `TTS #42` is not rendered.

- [ ] **Step 3: Add the TypeScript field**

In `Fontend/src/pages/BrowserIdentitiesPage.tsx`, add this optional field to `type BrowserProfile` after `last_used?: string | null;`:

```ts
  tts_profile_id?: number | string | null;
```

- [ ] **Step 4: Render the link in profile cards**

In `Fontend/src/pages/BrowserIdentitiesPage.tsx`, replace the footer block inside the profile card:

```tsx
                      <div className="mt-4 flex items-center justify-between text-xs text-slate-500">
                        <span>{profile.page_target ? 'page target set' : 'no page target'}</span>
                        <span>{toVietnamTime(profile.last_used)}</span>
                      </div>
```

with:

```tsx
                      <div className="mt-4 flex items-center justify-between text-xs text-slate-500">
                        <span>
                          {profile.platform === 'tiktok' && profile.tts_profile_id
                            ? `TTS #${profile.tts_profile_id}`
                            : profile.page_target
                              ? 'page target set'
                              : 'no page target'}
                        </span>
                        <span>{toVietnamTime(profile.last_used)}</span>
                      </div>
```

- [ ] **Step 5: Render the link in the editor general panel**

In `Fontend/src/pages/BrowserIdentitiesPage.tsx`, change the general stats grid class from:

```tsx
                <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
```

to:

```tsx
                <div className="grid grid-cols-1 gap-4 md:grid-cols-4">
```

Then add this block after the `Last Used` card:

```tsx
                  {editingProfile.platform === 'tiktok' ? (
                    <div className="rounded-2xl border border-slate-200 bg-app-muted px-4 py-3">
                      <p className="text-[11px] font-semibold uppercase tracking-[0.18em] text-slate-500">TTS Profile</p>
                      <p className="mt-2 text-sm font-semibold text-slate-900">
                        {editingProfile.tts_profile_id ? `TTS #${editingProfile.tts_profile_id}` : 'not linked'}
                      </p>
                    </div>
                  ) : null}
```

- [ ] **Step 6: Run frontend test**

Run from `Fontend/`:

```bash
npm test -- src/__tests__/ux-copy.test.tsx --runInBand
```

Expected: PASS.

---

### Task 4: Full verification

**Files:**
- Verify only; no code changes expected.

- [ ] **Step 1: Run targeted backend tests**

Run:

```bash
PYTHONPATH=. pytest sever/tests/test_api_routes.py::test_tiktok_upload_profile_create_also_creates_linked_tts_account sever/tests/test_api_routes.py::test_legacy_browser_profile_routes_use_runtime_settings_store sever/tests/test_frontend_alignment.py -v
```

Expected: PASS.

- [ ] **Step 2: Run frontend targeted test**

Run from `Fontend/`:

```bash
npm test -- src/__tests__/ux-copy.test.tsx --runInBand
```

Expected: PASS.

- [ ] **Step 3: Run frontend build**

Run from `Fontend/`:

```bash
npm run build
```

Expected: PASS.

- [ ] **Step 4: Manual browser check**

Start the local stack:

```bash
./run.sh
```

Open the frontend at the configured Vite URL. In Browser Identities, create a TikTok upload profile with a session id if the UI exposes it. Confirm the card shows `TTS #<id>` after refresh. If the UI does not expose session id yet, create through API and refresh the page.

- [ ] **Step 5: Inspect changed files**

Run:

```bash
git diff -- sever/api/routes/crud.py sever/api/services/profiles.py sever/tests/test_api_routes.py sever/tests/test_frontend_alignment.py Fontend/src/pages/BrowserIdentitiesPage.tsx Fontend/src/__tests__/ux-copy.test.tsx
```

Expected: only the TikTok upload/TTS link changes are present.

---

## Self-Review

- Spec coverage: The plan creates a TTS account when a TikTok upload profile is added, stores the link as `tts_profile_id`, keeps both stores separate, and surfaces the link in API/UI.
- Placeholder scan: No TBD/TODO/fill-in-later steps remain. The only conditional instruction is for adapting an existing frontend mock shape, with concrete code provided.
- Type consistency: The link field is consistently named `tts_profile_id` in backend config, flattened API output, and frontend type/rendering.
