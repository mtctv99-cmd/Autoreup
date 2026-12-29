import test from 'node:test';
import assert from 'node:assert/strict';
import { maintenanceStages, stageCapacity } from '../src/pages/Settings/maintenanceUtils.ts';

const now = 100000;
const stages = ['tts', 'stt'];
const admission = { state: 'partial', observed_at_ms: now, configured_stages: stages, admitted_stages: ['tts'] };
const worker = { node_id: 'a', stages, online: true, last_seen_ms: now, admission, leased: 0 };
const read = (workers, stage = 'tts') => stageCapacity({ workers }, stage, 'a', now);

test('partial admission is stage specific and both reports must be fresh', () => {
  const workers = [worker, { ...worker, last_seen_ms: now - 90000 }, { ...worker, admission: null },
    { ...worker, admission: { ...admission, observed_at_ms: now - 90000 } },
    { ...worker, admission: { ...admission, state: 'blocked', admitted_stages: [] } },
    { ...worker, node_id: 'b' }, { ...worker, online: false }];
  const { online, admitted, blocked, unknown } = read(workers);
  assert.deepEqual([online, admitted, blocked, unknown], [5, 1, 1, 3]);
  assert.equal(read(workers, 'stt').blocked, 2);
  assert.equal(read(workers, 'stt').admitted, 0);
});

test('count workers once per assigned stage and separate unresolved leases', () => {
  const assignments = [1, 2].map(task_id => ({ task_id, job_id: task_id, stage: 'tts' }));
  const workers = [{ ...worker, leased: 2, assignments }, { ...worker, leased: 1 }];
  assert.equal(read(workers).busy, 1);
  assert.equal(read(workers, 'stt').busy, 0);
  assert.equal(read(workers).uncertain, 1);
  assignments[1].stage = 'stt';
  assert.equal(read(workers, 'stt').busy, 1);
});

test('idle stages appear even without workers or queue rows', () => {
  const data = { workers: [], queues: [{ stage: 'tts' }], pool_stages: { shared: stages } };
  assert.deepEqual([...maintenanceStages(data, ['download'], false)], ['tts', 'download', 'stt']);
  assert.deepEqual([...maintenanceStages(data, ['download'], true)], ['download']);
});
