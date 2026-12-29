import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

let server, SchedulerSignals;
before(async () => {
  server = await createServer({ configFile: false, envFile: false, esbuild: { jsx: 'automatic' },
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  ({ SchedulerSignals } = await server.ssrLoadModule('/src/pages/Settings/SchedulerPanel.tsx'));
});
after(() => server?.close());

function render(row, discovery) {
  const data = { discovery, profile_backlog: [{ stage: 'stt', stt_profile: null, eligible_count: 1,
    oldest_due_age_sec: 20, matching_online: 1, matching_admitted: 0, unknown_profile: 1, ...row }] };
  return renderToStaticMarkup(createElement(SchedulerSignals, { data }));
}

test('missing legacy telemetry does not establish denial', () => {
  const html = render({});
  assert.match(html, /1 worker trực tuyến chưa cung cấp đủ dữ liệu để xác định quyền nhận tác vụ/);
  assert.doesNotMatch(html, /chưa được phép|đã báo cấu hình phù hợp|trống/);
});

test('only legacy totals overlap with unknown workers', () => {
  for (const [stt_profile, matching_online] of [[null, 3], ['pinned', 2]]) {
    const html = render({ stt_profile, matching_online });
    assert.match(html, /2 worker trực tuyến đã báo cấu hình phù hợp/);
    assert.match(html, /0 worker báo được phép nhận tác vụ/);
    assert.match(html, /1 worker trực tuyến chưa cung cấp/);
  }
});

test('a missing confirmed pin remains visible alongside incomplete reports', () => {
  const html = render({ stt_profile: 'pinned', matching_online: 0 });
  assert.match(html, /Chưa có worker trực tuyến nào xác nhận cấu hình STT phù hợp/);
  assert.match(html, /1 worker trực tuyến chưa cung cấp/);
});

test('admitted or empty groups do not warn, zero heartbeat age is visible', () => {
  for (const row of [{ matching_online: 2, matching_admitted: 1 }, { eligible_count: 0 }]) {
    const html = render(row, { status: 'fresh', heartbeat_age_sec: 0 });
    assert.doesNotMatch(html, /Tác vụ đến hạn/);
    assert.match(html, /Tín hiệu cách đây 0 giây/);
  }
});
