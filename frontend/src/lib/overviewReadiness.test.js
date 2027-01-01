import { overviewReadiness } from './overviewReadiness';
import { HEALTH_STALE_MS } from './consoleUtils';

const now = Date.parse('2027-01-01T06:30:00Z');
const stamp = (age = 0) => new Date(now - age).toISOString();
const record = (scope, scope_id, state = 'TRIPPED', block_exits = false) =>
  ({ scope, scope_id, state, block_exits, updated_at: stamp(86400000) });

function evaluate({ records = [], state = {}, health = {}, source = 'admin', fresh = true,
  accounts, checkedAt = now, tenant = 'one', accountKillActive = false, streamMode } = {}) {
  return overviewReadiness({
    state: {
      trade_mode: 'SHADOW', source: 'kill_switch_manager', records,
      active_count: records.filter(r => !['INACTIVE', 'CLEARED'].includes(r?.state)).length,
      legacy_kill_switch: { publisher_seen: true, active: false },
      divergence: { divergent: false, durable_global_active: false },
      ...state,
    },
    checkedAt, accounts,
  }, tenant, {
    source,
    summary: {
      status: 'ok', readiness: { ready: true }, trade_mode: 'SHADOW', timestamp: stamp(),
      tracked_account_count: 1,
      per_account_staleness: [{ stale: false, last_sync_ts: stamp(40000) }],
      kill_switch: { ready: true, source: 'not_live', legacy_active: false, divergent: false, active_count: 0 },
      ...health,
    },
  }, fresh, now, { accountKillActive, streamMode });
}

test.each([
  [record('GLOBAL', 'GLOBAL'), 'Global · Entries blocked'],
  [record('TENANT', 'one', 'CLEAR_PENDING', true), 'Selected tenant · Entries and exits blocked (clear pending)'],
  [record('ACCOUNT', 'A'), 'Account · Entries blocked'],
  [record('STRATEGY', 'ema20'), 'Strategy · Entries blocked'],
])('applicable %j overrides healthy SHADOW diagnostics', (r, detail) => {
  expect(evaluate({ records: [r], accounts: ['A'] })).toEqual({
    status: 'blocked', title: 'Kill switch tripped', detail,
  });
});

test('confirmed trips survive missing health data and aggregate conflicts', () => {
  const records = [record('GLOBAL', 'GLOBAL'), record('ACCOUNT', 'A', 'TRIPPED', true)];
  const verdict = evaluate({ records, state: { active_count: 0 }, source: 'public', accounts: ['A'] });
  expect(verdict.detail).toMatch(/Global .*Account .*Entries and exits blocked/);
  expect(verdict.status).toBe('blocked');
  expect(evaluate({ state: { legacy_kill_switch: { active: true } } }).title).toBe('Kill switch tripped');
  expect(evaluate({ state: { source: 'risk_manager', kill_switch_activated: true } }).title).toBe('Kill switch tripped');
});

test('only confirmed unrelated scopes and cleared records can be ignored', () => {
  const records = [record('TENANT', 'two'), record('ACCOUNT', 'B'), record('GLOBAL', 'GLOBAL', 'CLEARED')];
  expect(evaluate({ records }).status).toBe('unknown');
  expect(evaluate({ records, accounts: ['A'] }).status).toBe('healthy');
  expect(evaluate({ records, accounts: ['A'], tenant: 'two' }).status).toBe('blocked');
  expect(evaluate({ records: [record('GLOBAL', 'GLOBAL', 'INACTIVE')] }).status).toBe('healthy');
});

test('missing reads or other failed checks never imply a switch trip', () => {
  expect(overviewReadiness(null, 'one', null, true, now).title).toBe('Unverified');
  expect(evaluate({ health: { readiness: { ready: false, reason: 'runtime_not_ready' } } })).toEqual({
    status: 'blocked', title: 'Blocked', detail: 'runtime_not_ready',
  });
});

test.each([
  { source: 'public' }, { fresh: false }, { tenant: '' }, { accountKillActive: true }, { streamMode: 'LIVE' },
  { checkedAt: now - HEALTH_STALE_MS - 1 }, { checkedAt: now + 1 },
  { state: { source: 'risk_manager', kill_switch_activated: false } },
  { state: { active_count: 1 } }, { state: { records: null } },
  { state: { divergence: { divergent: true } } }, { state: { divergence: null } },
  { state: { legacy_kill_switch: { active: false, publisher_seen: false } } },
  { records: [null] }, { records: [record('UNKNOWN', 'X')] },
  { records: [record('TENANT', '', 'TRIPPED')] }, { records: [record('GLOBAL', 'GLOBAL', 'UNKNOWN')] },
  { health: { timestamp: stamp(HEALTH_STALE_MS + 1) } }, { health: { timestamp: stamp(-6000) } },
  { health: { trade_mode: 'LIVE' } }, { health: { kill_switch: null } },
  { health: { tracked_account_count: 2 } },
  { health: { per_account_staleness: [{ stale: true, last_sync_ts: stamp() }] } },
  { health: { per_account_staleness: [{ stale: false, last_sync_ts: stamp(180001) }] } },
])('unverified evidence %j removes green', options => {
  expect(evaluate(options).title).toBe('Unverified');
});

test('LIVE requires an independent matching health summary', () => {
  const state = { trade_mode: 'LIVE' };
  const health = { trade_mode: 'LIVE' };
  expect(evaluate({ state, health }).status).toBe('unknown');
  health.kill_switch = { ready: true, source: 'kill_switch_manager', active_count: 0,
    divergent: false, legacy_active: false };
  expect(evaluate({ state, health }).status).toBe('healthy');
  health.kill_switch.active_count = 1;
  expect(evaluate({ state, health }).status).toBe('unknown');
});
