# Facebook Page Scan Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a Scan Pages flow that discovers Facebook Pages from a logged-in account profile and creates separate Page upload targets.

**Architecture:** Keep the personal Facebook browser profile as a login identity and create separate child upload profiles for Pages. Backend adds a read-only scan endpoint that extracts normalized candidates from the open Chromium DevTools session; frontend adds a Facebook Pages panel in the existing browser identity editor and uses the existing create profile endpoint to persist Page targets.

**Tech Stack:** FastAPI route functions, Python urllib/websocket DevTools calls, SQLite-backed browser profile service, React 19 + TypeScript + Vitest.

---

## File Structure

- Modify `sever/api/routes/crud.py`: add Page candidate normalization, DevTools DOM scanner, and `/api/profiles/browser/{profile_id}/facebook-pages/scan` endpoint.
- Modify `sever/tests/test_api_routes.py`: add unit tests for Page candidate normalization, unsupported platform, and scan endpoint response shape with monkeypatched scanner.
- Modify `Fontend/src/pages/BrowserIdentitiesPage.tsx`: add Page candidate types, scan/create state, Facebook Pages panel, and create-target behavior.
- Modify `Fontend/src/__tests__/ux-copy.test.tsx`: add UI test for scanning Pages and posting a Page upload profile payload.

---

### Task 1: Backend Page scan normalization and endpoint

**Files:**
- Modify: `sever/api/routes/crud.py`
- Test: `sever/tests/test_api_routes.py`

- [ ] **Step 1: Write failing backend tests**

Add these tests near the existing Facebook readiness tests in `sever/tests/test_api_routes.py`:

```python
def test_normalize_facebook_page_candidates_deduplicates_and_extracts_targets() -> None:
    candidates = crud.normalize_facebook_page_candidates(
        [
            {"name": "Example Page", "url": "https://www.facebook.com/example.page?ref=bookmarks"},
            {"name": "Example Page Duplicate", "url": "https://www.facebook.com/example.page/"},
            {"name": "Not Facebook", "url": "https://example.com/page"},
            {"name": "Profile Link", "url": "https://www.facebook.com/profile.php?id=123456"},
            {"name": "Blank", "url": ""},
        ]
    )

    assert candidates == [
        {
            "page_id": "example.page",
            "page_name": "Example Page",
            "page_url": "https://www.facebook.com/example.page",
            "page_target": "example.page",
        },
        {
            "page_id": "123456",
            "page_name": "Profile Link",
            "page_url": "https://www.facebook.com/profile.php?id=123456",
            "page_target": "123456",
        },
    ]


@pytest.mark.asyncio
async def test_scan_facebook_pages_rejects_non_facebook_profile() -> None:
    BrowserProfilesDB.upsert(
        "yt-main",
        "YouTube Main",
        platform="youtube",
        type="upload",
        config={},
    )

    response = await crud.scan_facebook_pages("yt-main")

    assert response["success"] is False
    assert response["data"]["status"] == "unsupported_platform"
    assert response["data"]["pages"] == []


@pytest.mark.asyncio
async def test_scan_facebook_pages_returns_normalized_candidates(monkeypatch: pytest.MonkeyPatch) -> None:
    BrowserProfilesDB.upsert(
        "fb-login",
        "FB Login",
        platform="facebook",
        type="upload",
        config={"facebook_role": "login", "profile_path": "data/browser_profiles/fb-login"},
    )

    def fake_scan(profile: dict) -> list[dict[str, str]]:
        assert profile["id"] == "fb-login"
        return [
            {"name": "News Page", "url": "https://www.facebook.com/news.page"},
            {"name": "Other Page", "url": "https://www.facebook.com/profile.php?id=98765"},
        ]

    monkeypatch.setattr(crud, "scan_facebook_pages_from_browser", fake_scan)

    response = await crud.scan_facebook_pages("fb-login")

    assert response["success"] is True
    assert response["data"]["status"] == "pages_found"
    assert response["data"]["pages"] == [
        {
            "page_id": "news.page",
            "page_name": "News Page",
            "page_url": "https://www.facebook.com/news.page",
            "page_target": "news.page",
        },
        {
            "page_id": "98765",
            "page_name": "Other Page",
            "page_url": "https://www.facebook.com/profile.php?id=98765",
            "page_target": "98765",
        },
    ]
```

- [ ] **Step 2: Run backend tests and verify they fail**

Run:

```bash
pytest sever/tests/test_api_routes.py -k "facebook_page_candidates or scan_facebook_pages" -v
```

Expected: FAIL because `normalize_facebook_page_candidates`, `scan_facebook_pages`, and `scan_facebook_pages_from_browser` do not exist.

- [ ] **Step 3: Implement normalization and scanner helpers**

In `sever/api/routes/crud.py`, add `quote`, `unquote`, and `parse_qs` to the existing urllib imports if needed:

```python
from urllib.parse import parse_qs, quote, unquote, urlparse
```

Add these helper functions after `read_facebook_session_from_browser_profile`:

```python
def _clean_facebook_page_url(url: str) -> tuple[str, str] | None:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if host not in {"facebook.com", "www.facebook.com", "m.facebook.com"}:
        return None

    if parsed.path == "/profile.php":
        page_id = parse_qs(parsed.query).get("id", [""])[0].strip()
        if not page_id:
            return None
        return page_id, f"https://www.facebook.com/profile.php?id={quote(page_id)}"

    path_parts = [unquote(part).strip() for part in parsed.path.split("/") if part.strip()]
    if not path_parts:
        return None
    if path_parts[0] in {"pages", "groups", "watch", "events", "friends", "messages", "notifications", "settings", "help", "marketplace"}:
        return None

    page_target = path_parts[0]
    return page_target, f"https://www.facebook.com/{quote(page_target, safe='')}"


def normalize_facebook_page_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    for candidate in candidates:
        cleaned = _clean_facebook_page_url(str(candidate.get("url") or ""))
        if cleaned is None:
            continue
        page_target, page_url = cleaned
        if page_target in seen_targets:
            continue
        seen_targets.add(page_target)
        page_name = str(candidate.get("name") or page_target).strip() or page_target
        normalized.append(
            {
                "page_id": page_target,
                "page_name": page_name,
                "page_url": page_url,
                "page_target": page_target,
            }
        )
    return normalized


def scan_facebook_pages_from_browser(profile: dict) -> list[dict[str, str]]:
    profile_id = str(profile.get("id") or "")
    devtools_port = int(profile.get("devtools_port") or browser_profile_devtools_port(profile_id))
    endpoint = f"http://127.0.0.1:{devtools_port}/json"
    try:
        with urlopen(endpoint, timeout=2) as response:
            targets = json.loads(response.read().decode("utf-8"))
    except Exception:
        logger.debug("Facebook DevTools endpoint unavailable on port %s", devtools_port, exc_info=True)
        return []

    websocket_url = None
    for target in targets if isinstance(targets, list) else []:
        candidate_url = str(target.get("url") or "")
        if "facebook.com" in candidate_url and target.get("webSocketDebuggerUrl"):
            websocket_url = target["webSocketDebuggerUrl"]
            break
    if websocket_url is None:
        return []

    try:
        import websocket  # type: ignore
    except Exception:
        logger.debug("websocket-client unavailable for Facebook Page scan", exc_info=True)
        return []

    expression = """
(() => Array.from(document.querySelectorAll('a[href]')).map((anchor) => ({
  name: (anchor.innerText || anchor.getAttribute('aria-label') || anchor.textContent || '').trim(),
  url: anchor.href || ''
})).filter((item) => item.url.includes('facebook.com') && item.name.length > 0).slice(0, 200))()
""".strip()

    try:
        ws = websocket.create_connection(websocket_url, timeout=2)
        try:
            ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {"expression": expression, "returnByValue": True}}))
            while True:
                message = json.loads(ws.recv())
                if message.get("id") != 1:
                    continue
                value = message.get("result", {}).get("result", {}).get("value", [])
                return value if isinstance(value, list) else []
        finally:
            ws.close()
    except Exception:
        logger.debug("Failed to scan Facebook Pages via DevTools on port %s", devtools_port, exc_info=True)
        return []
```

- [ ] **Step 4: Add scan route**

In `sever/api/routes/crud.py`, add this route after `check_facebook_readiness`:

```python
@router.post("/profiles/browser/{profile_id}/facebook-pages/scan")
async def scan_facebook_pages(profile_id: str) -> dict:
    profile = await _get_browser_profile_or_404(profile_id)
    if str(profile.get("platform") or "").lower() != "facebook":
        return ok(
            {
                "status": "unsupported_platform",
                "message": "Profile này không phải Facebook profile.",
                "pages": [],
            },
            success=False,
        )

    raw_candidates = scan_facebook_pages_from_browser(profile)
    pages = normalize_facebook_page_candidates(raw_candidates)
    if not pages:
        return ok(
            {
                "status": "no_pages_found",
                "message": "Không tìm thấy Page. Hãy mở Facebook profile, vào khu vực Pages/switch profile, rồi scan lại.",
                "pages": [],
            },
            success=False,
        )

    return ok(
        {
            "status": "pages_found",
            "message": f"Tìm thấy {len(pages)} Facebook Page.",
            "pages": pages,
        }
    )
```

- [ ] **Step 5: Run backend tests and verify they pass**

Run:

```bash
pytest sever/tests/test_api_routes.py -k "facebook_page_candidates or scan_facebook_pages" -v
```

Expected: PASS.

- [ ] **Step 6: Commit backend scan endpoint**

```bash
git add sever/api/routes/crud.py sever/tests/test_api_routes.py
git commit -m "Add Facebook Page scan endpoint"
```

---

### Task 2: Frontend Facebook Pages panel

**Files:**
- Modify: `Fontend/src/pages/BrowserIdentitiesPage.tsx`
- Test: `Fontend/src/__tests__/ux-copy.test.tsx`

- [ ] **Step 1: Write failing frontend test**

Add this test near the existing Browser Identities Facebook tests in `Fontend/src/__tests__/ux-copy.test.tsx`:

```tsx
it('scans Facebook Pages and creates a Page upload target from a login identity', async () => {
  const postBodies: unknown[] = [];
  mockedApiRequest.mockImplementation(async (path, options) => {
    const url = String(path);
    if (url === '/api/profiles/browser') {
      if (options?.method === 'POST') {
        postBodies.push(options.body);
        return { id: 'fb-page-news' };
      }
      return {
        upload_profiles: [
          {
            id: 'fb-login',
            name: 'FB Login Account',
            platform: 'facebook',
            type: 'upload',
            facebook_role: 'login',
            cookies_valid: true,
          },
        ],
        system_profiles: [],
      };
    }
    if (url === '/api/profiles/browser/fb-login/facebook-pages/scan') {
      return {
        status: 'pages_found',
        message: 'Tìm thấy 1 Facebook Page.',
        pages: [
          {
            page_id: 'news.page',
            page_name: 'News Page',
            page_url: 'https://www.facebook.com/news.page',
            page_target: 'news.page',
          },
        ],
      };
    }
    return {};
  });

  renderWithRouter(<BrowserIdentityEditorPage profileId="fb-login" onBack={() => undefined} />);

  await waitFor(() => expect(screen.getByText('Facebook Pages')).toBeTruthy());
  fireEvent.click(screen.getByRole('button', { name: /Scan Pages/i }));
  await waitFor(() => expect(screen.getByText('News Page')).toBeTruthy());
  fireEvent.click(screen.getByRole('button', { name: /Create upload target/i }));

  await waitFor(() => expect(postBodies).toHaveLength(1));
  expect(postBodies[0]).toMatchObject({
    platform: 'facebook',
    type: 'upload',
    name: 'News Page',
    channel_name: 'News Page',
    facebook_role: 'page',
    parent_profile_id: 'fb-login',
    page_id: 'news.page',
    page_name: 'News Page',
    page_url: 'https://www.facebook.com/news.page',
    page_target: 'news.page',
  });
});
```

- [ ] **Step 2: Run frontend test and verify it fails**

Run:

```bash
cd Fontend && npx vitest run src/__tests__/ux-copy.test.tsx -t "scans Facebook Pages"
```

Expected: FAIL because the Facebook Pages panel and Scan Pages button do not exist.

- [ ] **Step 3: Add frontend types and state**

In `Fontend/src/pages/BrowserIdentitiesPage.tsx`, add these types after `FacebookReadinessResponse`:

```tsx
type FacebookPageCandidate = {
  page_id: string;
  page_name: string;
  page_url: string;
  page_target: string;
};

type FacebookPageScanResponse = {
  status: string;
  message?: string;
  pages: FacebookPageCandidate[];
};
```

Inside `BrowserIdentityEditorPage`, add state after the existing `message` state:

```tsx
const [facebookPageCandidates, setFacebookPageCandidates] = useState<FacebookPageCandidate[]>([]);
const [scanningFacebookPages, setScanningFacebookPages] = useState(false);
const [creatingFacebookPageTarget, setCreatingFacebookPageTarget] = useState<string | null>(null);
```

Add this memo after `selectedProfile`:

```tsx
const existingFacebookPageTargets = useMemo(
  () => new Set(uploadProfiles
    .filter((profile) => profile.platform === 'facebook' && profile.facebook_role === 'page')
    .map((profile) => profile.page_target)
    .filter(Boolean)),
  [uploadProfiles]
);
```

- [ ] **Step 4: Add scan and create handlers**

In `BrowserIdentityEditorPage`, add these functions after `checkFacebookReadiness`:

```tsx
const scanFacebookPages = async (currentProfileId: string) => {
  setScanningFacebookPages(true);
  setMessage(null);
  setError(null);
  try {
    const result = await apiRequest<FacebookPageScanResponse>(
      `/api/profiles/browser/${currentProfileId}/facebook-pages/scan`,
      { method: 'POST' }
    );
    setFacebookPageCandidates(result.pages || []);
    setMessage(result.message || `Facebook Page scan: ${result.status}`);
  } catch (scanError) {
    setFacebookPageCandidates([]);
    setError(scanError instanceof Error ? scanError.message : 'Failed to scan Facebook Pages');
  } finally {
    setScanningFacebookPages(false);
  }
};

const createFacebookPageTarget = async (candidate: FacebookPageCandidate) => {
  if (!editingProfile?.id) return;
  setCreatingFacebookPageTarget(candidate.page_target);
  setMessage(null);
  setError(null);
  try {
    await apiRequest('/api/profiles/browser', {
      method: 'POST',
      body: {
        platform: 'facebook',
        type: 'upload',
        name: candidate.page_name,
        channel_name: candidate.page_name,
        facebook_role: 'page',
        parent_profile_id: editingProfile.id,
        page_id: candidate.page_id,
        page_name: candidate.page_name,
        page_url: candidate.page_url,
        page_target: candidate.page_target,
      },
    });
    setMessage(`Created Facebook Page upload target: ${candidate.page_name}`);
    await loadProfiles();
  } catch (createError) {
    setError(createError instanceof Error ? createError.message : 'Failed to create Facebook Page target');
  } finally {
    setCreatingFacebookPageTarget(null);
  }
};
```

- [ ] **Step 5: Render Facebook Pages panel**

In the `health` tab content, after the quick-action button container, add:

```tsx
{editingProfile.platform === 'facebook' && editingProfile.facebook_role === 'login' ? (
  <div className="rounded-2xl border border-slate-200 bg-white p-4">
    <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
      <div>
        <h3 className="text-sm font-semibold text-slate-800">Facebook Pages</h3>
        <p className="mt-1 text-xs leading-5 text-slate-500">
          Scan Page từ browser account đang mở, rồi tạo upload target riêng cho từng Page.
        </p>
      </div>
      <button
        type="button"
        disabled={scanningFacebookPages}
        onClick={() => void scanFacebookPages(editingProfile.id)}
        className="rounded-lg border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50 disabled:opacity-70"
      >
        {scanningFacebookPages ? 'Scanning...' : 'Scan Pages'}
      </button>
    </div>

    {facebookPageCandidates.length > 0 ? (
      <div className="mt-4 space-y-2">
        {facebookPageCandidates.map((candidate) => {
          const exists = existingFacebookPageTargets.has(candidate.page_target);
          return (
            <div key={candidate.page_target} className="flex flex-col gap-3 rounded-xl border border-slate-200 bg-app-muted px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <p className="text-sm font-semibold text-slate-900">{candidate.page_name}</p>
                <p className="mt-1 text-xs text-slate-500">{candidate.page_url}</p>
              </div>
              <button
                type="button"
                disabled={exists || creatingFacebookPageTarget === candidate.page_target}
                onClick={() => void createFacebookPageTarget(candidate)}
                className="rounded-lg bg-slate-900 px-3 py-2 text-xs font-semibold text-white transition-colors hover:bg-slate-800 disabled:bg-slate-300"
              >
                {exists ? 'Already added' : creatingFacebookPageTarget === candidate.page_target ? 'Creating...' : 'Create upload target'}
              </button>
            </div>
          );
        })}
      </div>
    ) : (
      <p className="mt-4 rounded-xl border border-dashed border-slate-200 px-4 py-3 text-xs text-slate-500">
        Chưa có Page candidate. Mở browser, vào khu vực Pages/switch profile của Facebook, rồi bấm Scan Pages.
      </p>
    )}
  </div>
) : null}
```

- [ ] **Step 6: Run frontend test and verify it passes**

Run:

```bash
cd Fontend && npx vitest run src/__tests__/ux-copy.test.tsx -t "scans Facebook Pages"
```

Expected: PASS.

- [ ] **Step 7: Commit frontend panel**

```bash
git add Fontend/src/pages/BrowserIdentitiesPage.tsx Fontend/src/__tests__/ux-copy.test.tsx
git commit -m "Add Facebook Page scan panel"
```

---

### Task 3: Verification pass

**Files:**
- Verify: `sever/tests/test_api_routes.py`
- Verify: `Fontend/src/__tests__/ux-copy.test.tsx`

- [ ] **Step 1: Run focused backend tests**

```bash
pytest sever/tests/test_api_routes.py -k "facebook" -v
```

Expected: PASS.

- [ ] **Step 2: Run focused frontend tests**

```bash
cd Fontend && npx vitest run src/__tests__/ux-copy.test.tsx -t "Facebook"
```

Expected: PASS.

- [ ] **Step 3: Run broader frontend copy tests**

```bash
cd Fontend && npx vitest run src/__tests__/ux-copy.test.tsx
```

Expected: PASS.

- [ ] **Step 4: Run git diff review**

```bash
git diff --stat HEAD~2..HEAD
```

Expected: Only the intended backend route/tests and frontend page/tests changed since the implementation commits.

- [ ] **Step 5: Manual UI smoke test**

Run the app stack:

```bash
./run.sh
```

Open Browser Identities, select a Facebook login profile, open the browser profile and log into Facebook, navigate to the Pages/switch profile area, click **Scan Pages**, verify candidates appear, create one target, and verify the new Page appears under Facebook Pages.

- [ ] **Step 6: Commit verification fixes if needed**

Only if Steps 1-5 required code changes:

```bash
git add Fontend/src/pages/BrowserIdentitiesPage.tsx Fontend/src/__tests__/ux-copy.test.tsx sever/api/routes/crud.py sever/tests/test_api_routes.py
git commit -m "Fix Facebook Page scan verification issues"
```

---

## Self-Review Notes

- Spec coverage: backend scan endpoint, DevTools extraction, normalized candidate fields, UI scan panel, child profile creation, error/no-pages state, and tests are all mapped to tasks.
- Placeholder scan: no TBD/TODO/fill-in-later steps remain.
- Type consistency: `FacebookPageCandidate`, `FacebookPageScanResponse`, `page_id`, `page_name`, `page_url`, and `page_target` match across backend responses, frontend state, and create payload.
