import { test, before, after } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { createServer } from 'vite';

let server, cacheDir, RetryForm;
before(async () => {
  cacheDir = await mkdtemp(join(tmpdir(), 'maintenance-test-'));
  server = await createServer({ cacheDir, configFile: false, envFile: false, esbuild: { jsx: 'automatic' },
    server: { middlewareMode: true, hmr: false, watch: null }, optimizeDeps: { noDiscovery: true } });
  ({ RetryForm } = await server.ssrLoadModule('/src/pages/Settings/Maintenance.tsx'));
});
after(async () => {
  await server?.close();
  if (cacheDir) await rm(cacheDir, { recursive: true, force: true });
});

function render(patch = {}) {
  const task = { task_id: 23, status: 'dead_letter', revision: '12/4', can_retry: true,
    blocked_reason: null, run_after: '2099-01-01T20:30:00Z', ...patch };
  return renderToStaticMarkup(createElement(RetryForm, { task, disabled: false }));
}

test('conditional provider deadline appears before retry in Vietnam time', () => {
  assert.match(render(), /Nếu .*Retry-After.*03:30:00.*2\/1\/2099.*\(VN\).*0 giây.*Hẹn thử lại/);
});

test('no provider warning for pending, ordinary failures, blocked or unavailable deadlines', () => {
  for (const patch of [{ status: 'pending' }, { status: 'failed' }, { can_retry: false },
    { run_after: null }, { run_after: 'invalid' }, { run_after: '2000-01-01T00:00:00Z' }]) {
    assert.doesNotMatch(render(patch), /Retry-After/);
  }
  assert.doesNotMatch(render({ status: 'pending' }), /Hẹn thử lại/);
});

