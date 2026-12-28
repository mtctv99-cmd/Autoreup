import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { audioLabel, jobOutputs, jobStages, stageLabel, stageTargets } from '../src/pages/Jobs/outputs.ts';

const outputs = ['one', 'two', 'three'].map((channel_id, i) => ({
  channel_id, lane: i === 0 ? 'vi' : 'vi--c' + (i + 1), target_language: 'vi',
  tts_lane: i === 2 ? 'vi--c3' : 'vi', separate_vocals: i === 1,
}));

test('three channels in one language retain distinct renders, sharing translation and matching voices', () => {
  assert.deepEqual(jobOutputs({ outputs, target_languages: ['vi'] }), outputs);
  assert.equal(stageTargets({ stage: 'translate', language: 'vi' }, outputs), 'vi');
  assert.equal(stageLabel('separate_audio'), 'Tách giọng gốc, giữ nhạc nền');
  assert.equal(stageTargets({ stage: 'separate_audio', language: '' }, outputs), 'two');
  assert.equal(stageTargets({ stage: 'clean_chunk' }, outputs), '');
  assert.equal(stageTargets({ stage: 'tts', language: 'vi' }, outputs), 'one, two');
  assert.equal(stageTargets({ stage: 'overlay_chunk', language: 'vi--c2' }, outputs), 'two');
  assert.equal(audioLabel('original_vocals', outputs[1]), 'Giữ nguyên âm gốc');
  assert.equal(audioLabel('tts_dubbed', outputs[1]), 'Tách giọng gốc');
});

test('concurrent stages preserve each output and expose failures', () => {
  const stage_progress = [
    { stage: 'clean_chunk', done: 2, total: 2 },
    { stage: 'overlay_chunk', language: 'vi', running: 1, done: 1, total: 2 },
    { stage: 'overlay_chunk', language: 'vi--c2', failed: 1, done: 0, total: 2 },
  ];
  assert.deepEqual(jobStages({ stage_progress }).map(s => s.state), ['completed', 'running', 'failed']);
});

test('legacy jobs use existing lanes first and then fall back to language', () => {
  assert.deepEqual(jobOutputs({ outputs: [], lanes: [{ language: 'en' }], target_languages: ['vi'] }), [{ lane: 'en', target_language: 'en' }]);
  assert.equal(jobOutputs({ target_languages: ['vi'] })[0].lane, 'vi');
  assert.deepEqual(jobOutputs({}), []);
});

test('retry sends the exact output key for render and no language for shared cleanup', async t => {
  const server = await createServer({ configFile: false, envFile: false, server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  t.after(() => server.close());
  const { retryJobStage, updateBrowserProfile, createJob } = await server.ssrLoadModule('/src/lib/api.ts');
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: { getItem: () => null } });
  t.after(() => storage ? Object.defineProperty(globalThis, 'sessionStorage', storage) : delete globalThis.sessionStorage);
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([url, init.method, JSON.parse(init.body)]);
    return Response.json({ data: {} });
  });
  for (const o of outputs) await updateBrowserProfile(o.channel_id, { language: o.target_language, separate_vocals: o.separate_vocals });
  await createJob({ target_channels: outputs.map(o => o.channel_id) });
  assert.deepEqual(calls.splice(0), [
    ['/api/profiles/browser/one', 'PUT', { language: 'vi', separate_vocals: false }],
    ['/api/profiles/browser/two', 'PUT', { language: 'vi', separate_vocals: true }],
    ['/api/profiles/browser/three', 'PUT', { language: 'vi', separate_vocals: false }],
    ['/api/v2/jobs', 'POST', { target_channels: ['one','two','three'] }],
  ]);
  for (const output of outputs) await retryJobStage('j1', 'overlay_chunk', output.lane);
  await retryJobStage('j1', 'separate_audio');
  await retryJobStage('j1', 'clean_chunk');
  assert.deepEqual(calls, [
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi--c2' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi--c3' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'separate_audio' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'clean_chunk' }],
  ]);
});

test('quality panel distinguishes warnings, unmeasured checks and partial GPU costs', async t => {
  const { createElement } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({ configFile: false, envFile: false, esbuild: { jsx: 'automatic' }, server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  t.after(() => server.close());
  const { CleanupSummary } = await server.ssrLoadModule('/src/pages/Jobs/CleanupSummary.tsx');
  const lanes = outputs.map((o, i) => ({ ...o, clean_lane: i === 2 ? 'vi--c3' : '' }));
  const job = {
    cleanup_reports: [
      { stage: 'clean_chunk', language: '', chunk_index: 0, cleanup: { engine: 'lama', qa: { status: 'warning', subtitle: { status: 'warning', samples: 3, suspect: 1 }, blur: { status: 'ok' }, logo: { status: 'not_measured' } } } },
      { stage: 'final_concat', language: 'vi--c3', cleanup: null, qa: { status: 'warning', drift_ms: 175, threshold_ms: 150 } },
    ],
    stage_attempts: [{stage: 'clean_chunk', language: '', attempts: 4, retries: 2, finished_wall_ms: null}],
    cost_estimate: { cleanup_gpu_infer_ms: 3600, gpu_usd_per_hour: 2, cleanup_gpu_usd: 0.002, ai_usd: null },
  };
  const render = () => renderToStaticMarkup(createElement(CleanupSummary, {job, outputs: lanes}));
  const html = render();
  for (const value of ['one, two', 'three', '1/3 mẫu', 'Chưa đo', 'Không có cảnh báo', '175 ms', '0,002 USD', '2 lượt thử lại', 'Chưa có dữ liệu thanh toán']) assert.ok(html.includes(value), value);
  job.cost_estimate = { cleanup_gpu_usd: null };
  assert.match(render(), /Chưa đặt đơn giá GPU/);
});
