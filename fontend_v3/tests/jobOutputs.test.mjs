import { sideTask, shouldPollJob } from '../src/pages/Jobs/outputs.ts';
import { retryDelay } from '../src/pages/Settings/maintenanceUtils.ts';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'vite';
import { cleanupGroups, cleanupTargets, renderGroups, audioLabel, jobOutputs, jobStages, stageLabel, stageTargets } from '../src/pages/Jobs/outputs.ts';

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

test('ready videos poll live side work and ignore default or terminal states', () => {
  const job = {status:'ready_local', thumbnail_state:'pending', stages:{thumbnail:'pending'}};
  assert.equal(shouldPollJob(job), false);
  for (const stage of ['metadata','thumbnail']) {
    const p = {stage, total:1, done:0, running:0, failed:0};
    const live = {...job, stage_progress:[p]};
    assert.equal(shouldPollJob(live), true);
    p.running = 1;
    assert.equal(shouldPollJob(live), true);
    const cancelled = {...live, status:'cancelled'};
    assert.equal(shouldPollJob(cancelled), false);
    assert.ok(jobStages(cancelled).every(s => s.state === 'cancelled'));
    p.running = 0;
    p.failed = 1;
    assert.equal(shouldPollJob(live), false);
    p.failed = 0;
    p.done = 1;
    assert.equal(shouldPollJob(live), false);
    assert.equal(jobStages(live).filter(s => s.name === stage).length, 1);
  }
});

test('partial progress retains fallback thumbnail and shared overlay channels', () => {
  const rows = jobStages({thumbnail_state:'done', stage_progress:[{stage:'overlay_chunk', language:'vi', done:1, total:1}]});
  assert.equal(rows[1].name, 'thumbnail');
  assert.equal(rows[1].state, 'completed');
  assert.equal(stageTargets(rows[0].progress, outputs.map(o => ({...o, overlay_lane:'vi'}))), 'one, two, three');
});

test('maintenance selection is unique and scoped to job and side stage', () => {
  const task = {job_id:'j', stage:'metadata', task_id:9, revision:'1/0/2', status:'dead_letter', can_retry:true, blocked_reason:null};
  const tasks = [task, {...task,job_id:'other'}, {...task,stage:'overlay_chunk'}];
  assert.equal(sideTask(tasks,'j','metadata'),task);
  assert.equal(sideTask(tasks,'j','overlay_chunk'),undefined);
  assert.equal(sideTask([...tasks,task],'j','metadata'),undefined);
  assert.equal(retryDelay(task,'0'),0);
  for (const invalid of [{revision:''},{task_id:0},{can_retry:false},{blocked_reason:'closed'},{status:'pending'}]) {
    assert.equal(retryDelay({...task,...invalid},'0'),null);
  }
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

const consumers = [
  { ...outputs[0], clean_lane: '' }, { ...outputs[1], clean_lane: '' },
  { ...outputs[1], channel_id: 'mirror', clean_lane: '' },
  { ...outputs[2], clean_lane: 'raw-group' },
  { lane: 'skip', clean_lane: '', skip_cleanup: true },
];

const overlayConsumers = [
  { ...consumers[1], overlay_lane: 'vi', tts_lane: 'other' },
  consumers[0], { ...consumers[2], overlay_lane: 'vi', tts_lane: 'other' }, consumers[3],
];

test('saved overlay aliases share progress and retry without merging final videos or audio', () => {
  const groups = renderGroups(overlayConsumers);
  assert.deepEqual(groups.map(g => g.label), ['two, mirror', 'one', 'three']);
  assert.deepEqual(groups.filter(g => g.canRetry).map(g => [g.lane, g.overlayLabel]),
    [['vi', 'two, one, mirror'], ['vi--c3', 'three']]);
  assert.deepEqual(groups.map(g => g.sharedOverlay), [true, true, false]);
  const targets = (stage, language) => stageTargets({ stage, language }, overlayConsumers);
  assert.equal(targets('overlay_chunk', 'vi'), 'two, one, mirror');
  assert.equal(targets('final_concat', 'vi'), 'one');
  assert.equal(targets('tts', 'other'), 'two, mirror');
  assert.equal(targets('separate_audio', ''), 'two, mirror');
  assert.equal(renderGroups([{ lane: ' ' }])[0].canRetry, false);
});

test('cleanup includes shared destinations and refuses unsafe selectors', () => {
  assert.deepEqual(cleanupGroups(consumers).map(g => [g.lane, g.label]),
    [['vi', 'one, two, mirror'], ['vi--c3', 'three']]);
  for (const extra of [{lane: '', clean_lane: ''}, {lane: '  ', clean_lane: ''},
    {lane: 'vi', clean_lane: 'other'}, {lane: 'vi', skip_cleanup: true}, {lane: 'unknown'}]) {
    assert.deepEqual(cleanupGroups([...consumers, extra]), []);
  }
  assert.deepEqual(cleanupGroups(jobOutputs({target_languages: ['vi']})), []);
  assert.deepEqual(cleanupGroups([consumers.at(-1)]), []);
});

test('retry sends output keys for targeted cleanup and omits language for all groups', async t => {
  const server = await createServer({ configFile: false, envFile: false, server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  t.after(() => server.close());
  const { retryJobStage, updateBrowserProfile, createJob, getMaintenance, planRetry } = await server.ssrLoadModule('/src/lib/api.ts');
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  Object.defineProperty(globalThis, 'sessionStorage', { configurable: true, value: { getItem: () => null } });
  t.after(() => storage ? Object.defineProperty(globalThis, 'sessionStorage', storage) : delete globalThis.sessionStorage);
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    calls.push([url, init.method ?? 'GET', init.body && JSON.parse(init.body)]);
    if (url === '/api/v2/maintenance') return Response.json({ data: { stages: [], tasks: [
      { job_id:'j1', stage:'thumbnail', task_id:42, revision:'7/1/3', status:'failed', can_retry:true, blocked_reason:null },
    ] } });
    return Response.json({ data: {} });
  });
  const target = sideTask((await getMaintenance()).tasks, 'j1', 'thumbnail');
  await planRetry(target, retryDelay(target, '0'));
  assert.deepEqual(calls.splice(0), [
    ['/api/v2/maintenance', 'GET', undefined],
    ['/api/v2/maintenance/retry', 'POST', {task_id:42, revision:'7/1/3', delay_seconds:0}],
  ]);
  for (const o of outputs) await updateBrowserProfile(o.channel_id, { language: o.target_language, separate_vocals: o.separate_vocals });
  await createJob({ target_channels: outputs.map(o => o.channel_id) });
  assert.deepEqual(calls.splice(0), [
    ['/api/profiles/browser/one', 'PUT', { language: 'vi', separate_vocals: false }],
    ['/api/profiles/browser/two', 'PUT', { language: 'vi', separate_vocals: true }],
    ['/api/profiles/browser/three', 'PUT', { language: 'vi', separate_vocals: false }],
    ['/api/v2/jobs', 'POST', { target_channels: ['one','two','three'] }],
  ]);
  for (const group of renderGroups(overlayConsumers).filter(g => g.canRetry)) {
    await retryJobStage('j1', 'overlay_chunk', group.lane);
  }
  assert.deepEqual(calls.splice(0), [
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi--c3' }],
  ]);
  for (const output of outputs) await retryJobStage('j1', 'overlay_chunk', output.lane);
  await retryJobStage('j1', 'separate_audio');
  await retryJobStage('j1', 'clean_chunk');
  for (const group of cleanupGroups(consumers)) await retryJobStage('j1', 'clean_chunk', group.lane);
  assert.deepEqual(calls, [
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi--c2' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'overlay_chunk', language: 'vi--c3' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'separate_audio' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'clean_chunk' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'clean_chunk', language: 'vi' }],
    ['/api/v2/jobs/j1/retry', 'POST', { stage: 'clean_chunk', language: 'vi--c3' }],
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

test('shared renders have one action per producer and list every affected destination', () => {
  const shared = [outputs[1], { ...outputs[0], skip_cleanup: true, clean_lane: '' },
    { ...outputs[1], channel_id: 'three' }];
  const groups = renderGroups(shared);
  assert.deepEqual(groups.map(g => [g.lane, g.label]), [['vi--c2', 'two, three'], ['vi', 'one']]);
  assert.deepEqual(groups[0].destinations, [shared[0], shared[2]]);
  for (const stage of ['overlay_chunk', 'final_concat']) {
    assert.equal(stageTargets({ stage, language: 'vi--c2' }, shared), 'two, three');
  }
  assert.equal(stageTargets({ stage: 'separate_audio' }, shared), 'two, three');
  assert.equal(cleanupTargets(shared), 'two, three');
  assert.equal(stageTargets({ stage: 'clean_chunk' }, shared), '');
  assert.equal(renderGroups(jobOutputs({ target_languages: ['vi'] }))[0].label, 'vi');
});
