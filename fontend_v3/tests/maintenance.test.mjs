import test from 'node:test';
import assert from 'node:assert/strict';
import { capacity, pools, resolveScale, currentAccepted, retryDelay, confirmed } from '../src/pages/Settings/maintenanceUtils.ts';

const task = { task_id: 23, status: 'failed', revision: '12/4', can_retry: true, blocked_reason: null };
test('wait requires explicit whole seconds within Rust limits', () => {
  for (const value of ['', ' ', '-1', '1.5', '1e3', '604801']) assert.equal(retryDelay(task, value), null);
  assert.equal(retryDelay(task, '0'), 0);
  assert.equal(retryDelay({...task, status: 'dead_letter'}, '604800'), 604800);
});
test('pending, blocked, stale or unsafe tasks cannot be submitted', () => {
  for (const patch of [{status:'pending'}, {can_retry:false}, {blocked_reason:'review_delivery'}, {revision:''}, {task_id:2**54}])
    assert.equal(retryDelay({...task, ...patch}, '60'), null);
});
test('only a matching positive receipt with a timestamp confirms a retry', () => {
  const receipt = {scheduled:true, task_id:23, run_after:'2026-12-28T10:00:00Z'};
  assert.ok(confirmed(23, receipt));
  for (const patch of [{scheduled:false}, {task_id:22}, {run_after:'invalid'}]) assert.equal(confirmed(23, {...receipt,...patch}), false);
});
test('capability, offline heartbeat and node override remain distinct', () => {
  const data = {pool_node_id:'a',pool_profile:'specialized-24',controllable_roles:['tts'],pool_stages:{tts:['tts']},pool_bounds:{tts:[0,3,6]},workers:[{node_id:'a',online:false,stages:['tts'],last_seen_ms:12},{node_id:'b',online:true,leased:2,stages:['tts','stt'],last_seen_ms:40}],
    scale:[{node_id:'*',stage:'tts',desired:2},{node_id:'a',stage:'tts',desired:0}]};
  assert.deepEqual(capacity(data,'tts','a'),{online:0,busy:0,role:"tts",last:12,desired:0,source:"Máy"});
  assert.deepEqual(capacity(data,'tts','*'),{online:1,busy:1,role:"tts",last:40,desired:0,source:"Máy"});
  assert.equal(capacity(data,'stt','a').last,0);
});

test('metadata shares the configured host job_init pool', () => {
  const data = {workers:[],scale:[{node_id:'b',stage:'job_init',desired:0}], pool_node_id:'b',
    pool_profile:'specialized-24',controllable_roles:['job_init'],pool_bounds:{job_init:[0,1,2]},pool_stages:{job_init:['job_init','metadata']}};
  assert.equal(capacity(data,'metadata','*').desired,0);
  assert.equal(capacity(data,'metadata','a').desired,undefined);
  assert.equal(capacity({...data,pool_profile:undefined},'job_init','b').desired,undefined);
});

test('host, global and profile precedence matches controls and stage counts', () => {
  const base = {workers:[],pool_node_id:'a',pool_profile:'specialized-24',controllable_roles:['job_init'],
    pool_bounds:{job_init:[0,1,2]}, pool_stages:{job_init:['job_init','metadata']}};
  for (const local of [undefined,-1,0,2]) for (const global of [undefined,-1,0,2]) {
    const scale = [['old',2],['*',global],['a',local]].filter(([,v]) => v !== undefined)
      .map(([node_id,desired]) => ({node_id,desired,stage:'job_init'}));
    const data = {...base,scale};
    const fallback = global >= 0 ? global : 1;
    const desired = local >= 0 ? local : fallback;
    const source = local >= 0 ? 'Máy' : global >= 0 ? 'Toàn hệ thống' : 'Cấu hình ban đầu';
    for (const node of ['a','*']) {
      assert.deepEqual(resolveScale(data,pools(data)[0],node),{target:'a',selected:local ?? -1,fallback,desired,source});
      const counts = capacity(data,'metadata',node);
      assert.equal(counts.desired,desired);
      assert.equal(counts.source,source);
    }
    assert.equal(resolveScale(data,pools(data)[0],'old'),undefined);
    for (const field of Object.keys(data).filter(k => k !== 'workers')) assert.deepEqual(pools({...data,[field]:undefined}),[]);
  }
});

test('accepted retries expire on replacement or removal and missing guards fail closed', () => {
  const accepted = new Set(['23/12/4']);
  assert.deepEqual(currentAccepted(accepted,[task]),accepted);
  assert.equal(currentAccepted(accepted,[{...task,revision:'13/4'}]).size,0);
  assert.equal(currentAccepted(accepted,[]).size,0);
  for (const field of Object.keys(task)) assert.equal(retryDelay({...task,[field]:undefined},'0'),null);
});
