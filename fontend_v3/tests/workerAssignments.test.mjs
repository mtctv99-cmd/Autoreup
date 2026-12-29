import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createServer } from 'vite';

test('worker inventory preserves mixed leases and legacy summaries', async (t) => {
  const server = await createServer({
    configFile: false, envFile: false,
    server: { middlewareMode: true, hmr: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  t.after(() => server.close());
  const { normalizeWorkerInfo } = await server.ssrLoadModule('/src/lib/api.ts');
  const assignments = [
    { task_id: 12, job_id: 'a', stage: 'translate' },
    { task_id: '9007199254740993', job_id: 'b', stage: 'tts' },
  ];
  const worker = normalizeWorkerInfo({ worker_id: 'shared', assignments: [...assignments, null, {}, { stage: 'tts' }] });
  assert.equal(worker.name, 'shared');
  assert.deepEqual(worker.assignments, assignments);
  const legacy = normalizeWorkerInfo({ current_job_id: 'a', stage: 'translate' });
  assert.equal(legacy.current_job_id, 'a');
  assert.equal(legacy.stage, 'translate');
  assert.equal(legacy.assignments, undefined);
  assert.deepEqual(normalizeWorkerInfo({ assignments: [] }).assignments, []);
  assert.equal(normalizeWorkerInfo({ assignments: {} }).assignments, undefined);
});
