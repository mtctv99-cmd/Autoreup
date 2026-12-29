import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { taskSummary, waitTime } from '../src/pages/Settings/maintenanceUtils.ts';

const pending = { status: 'pending', retry_count: 0, run_after: '2030-01-01T00:00:00Z' };
test('capacity and elapsed delay do not imply failure or admission', () => {
  const task = { ...pending, wait_kind: 'capacity', reason: 'gpu_oom', delay_elapsed: true };
  assert.equal(taskSummary(task), 'Chờ tài nguyên · Thiếu bộ nhớ GPU · Đã thử lại 0 lần');
  assert.equal(waitTime(task, String), 'Đã hết thời gian chờ lúc ' + task.run_after + ' · Vẫn chờ điều phối');
});
test('legacy retry, unknown reason and missing deadline', () => {
  assert.match(taskSummary({ ...pending, last_error_code: 'tts_failed' }), /^Đã xếp hàng thử lại · tts_failed/);
  assert.match(taskSummary({ ...pending, reason: 'unknown' }), /Chưa rõ nguyên nhân/);
  assert.equal(waitTime(pending, String), 'Sớm nhất từ ' + pending.run_after);
  assert.equal(waitTime({ ...pending, run_after: null }, String), '');
});
test('cancelled jobs block all four stage controls and submission, retaining job restart', () => {
  const page = readFileSync(new URL('../src/pages/Jobs/JobDetailPage.tsx', import.meta.url), 'utf8');
  assert.ok(page.includes('const stageRetryBlocked = published || job.status === "cancelled"'));
  assert.equal(page.split('disabled={busy || stageRetryBlocked').length - 1, 4);
  assert.ok(page.includes('if (stageRetryBlocked ||'));
  assert.ok(page.includes('["failed", "cancelled"].includes(job.status)') && page.includes('onClick={handleRetry}'));
});
