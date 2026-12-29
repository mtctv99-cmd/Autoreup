import test from 'node:test';
import assert from 'node:assert/strict';
import { workerStatus } from '../src/pages/Settings/workerStatus.ts';

const now = 1000000;
const worker = { worker_id: 'node-a-stt-12', node_id: 'node-a', stages: ['stt'], online: true, last_seen_ms: now, leased: 0 };
const ready = { state: 'ready', observed_at_ms: now, configured_stages: ['stt'], admitted_stages: ['stt'] };
const read = (admission, patch = {}, stale = false) => workerStatus({ ...worker, admission, ...patch }, stale, now);

test('heartbeat and admission expire independently at 90 seconds', () => {
  assert.equal(read(ready).role, 'stt');
  assert.equal(read(ready, { leased: 2 }).status, 'Đang bận');
  assert.equal(read(ready, { last_seen_ms: now - 89999 }).status, 'Sẵn sàng');
  for (const patch of [{ online: false }, { last_seen_ms: now - 90000 }]) assert.equal(read(ready, patch).status, 'Tín hiệu cũ');
  for (const a of [undefined, {state:'unknown'}, {...ready, observed_at_ms: now - 90000}]) assert.equal(read(a).admitted, undefined);
  assert.equal(read(ready, {}, true).status, 'Chưa rõ');
});

test('partial worker keeps lease and admission separate', () => {
  const result = read({...ready, state:'partial', configured_stages:['download','stt'], admitted_stages:['download'], reasons:{stt:'gpu_busy'}}, {leased:1});
  assert.equal(result.status, 'Nhận một phần');
  assert.deepEqual(result.admitted, ['download']);
  assert.match(result.action, /stt · GPU bận/);
});

test('repair and retry use only translated reasons', () => {
  const blocked = stt => read({...ready, state:'blocked', admitted_stages:[], reasons:{stt}});
  for (const key of ['gpu_config','gpu_inventory','gpu_probe','gpu_unavailable','constructor','untrusted']) {
    assert.equal(blocked(key).status, 'Cần kiểm tra');
    assert.ok(!blocked(key).action.includes(key));
  }
  for (const key of ['gpu_busy','gpu_temperature','gpu_memory','gpu_utilization','gpu_lock','retry_backoff']) assert.equal(blocked(key).status, 'Chờ tài nguyên');
});
