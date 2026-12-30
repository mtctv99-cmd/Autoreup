import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createServer } from 'vite';

const profile = { id: 'id/1', name: 'Kênh A', platform: 'youtube' };
const draft = {
  profile_id: profile.id, platform: profile.platform, destination: profile.id,
  delivery_id: 5, job_id: 'job-7', intent_key: 'intent-6', state: 'planned',
  title: 'Tập 1', sha256: 'a'.repeat(64), final_revision: 0, final_artifact_key: 'jobs/video.mp4',
};

async function load(t, path) {
  const server = await createServer({ configFile: false, envFile: false,
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  t.after(() => server.close());
  return server.ssrLoadModule('/src/lib/' + path + '.ts');
}

test('rejects switched accounts, incomplete content and non-planned rows before asking', async t => {
  const { confirmDraft } = await load(t, 'manualDrafts');
  for (const change of [{ profile_id: 'other' }, { platform: 'facebook' }, { destination: 'other' },
    { sha256: null }, { sha256: 'g'.repeat(64) }, { title: ' ' }, { state: 'ready' },
    { final_artifact_key: '' }, { final_revision: -1 }, { delivery_id: 2 ** 53 }]) {
    assert.equal(confirmDraft({ ...draft, ...change }, profile, () => assert.fail()), null);
  }
});

test('explicit consent identifies the exact target and content, cancellation returns no payload', async t => {
  const { confirmDraft } = await load(t, 'manualDrafts');
  assert.equal(confirmDraft(draft, profile, () => false), null);
  const payload = confirmDraft(draft, profile, prompt => {
    for (const label of ['công khai', profile.id, profile.name, profile.platform, draft.job_id,
      draft.sha256, draft.final_artifact_key, 'Bản 0', draft.title]) assert.ok(prompt.includes(label));
    return true;
  });
  assert.deepEqual(payload, { delivery_id: 5, intent_key: 'intent-6', final_revision: 0,
    final_artifact_key: draft.final_artifact_key, sha256: draft.sha256, metadata: { title: draft.title } });
});

test('authenticated settings never request auto-publish, review is read-only, approval is explicit', async t => {
  const api = await load(t, 'api');
  const original = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: { getItem: () => 'test-only' } });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'sessionStorage', original);
    else delete globalThis.sessionStorage;
  });
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(init.headers['X-API-Key'], 'test-only');
    requests.push([url, init.method ?? 'GET', init.body && JSON.parse(init.body)]);
    return Response.json({ data: { items: [draft] } });
  });
  await api.manualDraftPolicy(profile.id);
  await api.manualDraftPolicy(profile.id, true);
  await api.manualDraftPolicy(profile.id, false);
  assert.deepEqual((await api.reviewDrafts()).items, [draft]);
  const path = '/api/v2/deliveries/profiles/id%2F1/manual-drafts';
  assert.deepEqual(requests, [[path, 'GET', undefined], [path, 'PATCH', { delivery_plan_enabled: true }],
    [path, 'PATCH', { delivery_plan_enabled: false }], ['/api/v2/deliveries/review', 'GET', undefined]]);
  const payload = { delivery_id: 5, intent_key: draft.intent_key, final_revision: 0,
    final_artifact_key: draft.final_artifact_key, sha256: draft.sha256, metadata: { title: draft.title } };
  await api.approveDraft(payload);
  assert.deepEqual(requests.at(-1), ['/api/v2/deliveries/approve', 'POST', payload]);
});
