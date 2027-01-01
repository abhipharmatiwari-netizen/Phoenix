import type { KillSwitchRecord, KillSwitchStateResponse, OperatorHealthSummaryResponse } from '../client';
import type { HealthSummary } from '../types/health';
import { classifyOperatorHealth, HEALTH_STALE_MS, healthReasons } from './consoleUtils';

export interface SwitchSnapshot {
  state: KillSwitchStateResponse;
  checkedAt: number;
  accounts?: string[];
}

interface Verdict {
  status: 'healthy' | 'blocked' | 'unknown';
  title: string;
  detail: string;
}

function unverified(detail: string): Verdict {
  return { status: 'unknown', title: 'Unverified', detail };
}

function trip(detail: string): Verdict {
  return { status: 'blocked', title: 'Kill switch tripped', detail };
}

function restriction(record: KillSwitchRecord): string {
  const scope = record.scope === 'GLOBAL' ? 'Global' :
    record.scope === 'TENANT' ? 'Selected tenant' :
    record.scope === 'ACCOUNT' ? 'Account' : 'Strategy';
  const restriction = record.block_exits === true ? 'Entries and exits blocked' :
    record.block_exits === false ? 'Entries blocked' : 'Entries blocked, exit status unknown';
  return `${scope} · ${restriction}${record.state === 'CLEAR_PENDING' ? ' (clear pending)' : ''}`;
}

// Match the broker sync alert threshold in app/observability/alert_rules.py.
export function brokerSyncFresh(health: HealthSummary | null, now: number): boolean {
  const brokers = health?.per_account_staleness;
  return !!brokers?.length && brokers.length === health?.tracked_account_count &&
    brokers.every(b => {
      const last = Date.parse(b?.last_sync_ts || '');
      return b?.stale === false && !b.error_reason && last <= now + 5000 && now - last <= 180_000;
    });
}

export function overviewReadiness(
  snapshot: SwitchSnapshot | null,
  tenant: string,
  envelope: OperatorHealthSummaryResponse | null,
  streamFresh: boolean,
  now: number,
  evidence: { accountKillActive?: boolean; streamMode?: string } = {},
): Verdict {
  if (!snapshot) return unverified('Kill switch status unavailable');
  // Record timestamps describe the last transition, which can be days old.
  // Expire the authenticated read even if its replacement hangs.
  const { state, checkedAt, accounts } = snapshot;
  if (!Number.isFinite(checkedAt) || now < checkedAt || now - checkedAt > HEALTH_STALE_MS) {
    return unverified('Kill switch data is stale');
  }
  if (state.source === 'risk_manager' && state.kill_switch_activated === true) {
    return trip('Risk manager · Entries blocked');
  }
  if (state.source !== 'kill_switch_manager') return unverified('Durable switch status unavailable');

  const records = Array.isArray(state.records) ? state.records : [];
  const active = records.filter(r => r?.state === 'TRIPPED' || r?.state === 'CLEAR_PENDING');
  // Strategy switches apply by strategy ID across tenants, even between
  // selections. Account membership comes from the selected tenant's API.
  const relevant = active.filter(r => r.scope === 'GLOBAL' || r.scope === 'STRATEGY' ||
    (r.scope === 'TENANT' && tenant && r.scope_id === tenant) ||
    (r.scope === 'ACCOUNT' && accounts?.includes(r.scope_id)));
  if (relevant.length) return trip(Array.from(new Set(relevant.map(restriction))).join(' • '));
  if (state.legacy_kill_switch?.active === true) return trip('Risk manager · Entries blocked');

  const invalid = records.some(r => !r || !['GLOBAL', 'TENANT', 'ACCOUNT', 'STRATEGY'].includes(r.scope) ||
    typeof r.scope_id !== 'string' || !r.scope_id.trim() ||
    !['INACTIVE', 'CLEARED', 'TRIPPED', 'CLEAR_PENDING'].includes(r.state));
  if (!Array.isArray(state.records) || invalid || state.active_count !== active.length ||
      state.legacy_kill_switch?.publisher_seen !== true || state.legacy_kill_switch.active !== false ||
      state.divergence?.divergent !== false || state.divergence.durable_global_active !== false ||
      state.divergence.legacy_active === true ||
      state.kill_switch_activated === true || !tenant || active.some(r => r.scope === 'ACCOUNT' && !accounts)) {
    return unverified('Kill switch evidence is incomplete or inconsistent');
  }

  const health = envelope?.summary;
  if (!health || envelope.source !== 'admin') return unverified('Authenticated health data unavailable');
  const status = classifyOperatorHealth(health, envelope.source, now);
  if (status === 'unknown' || Date.parse(health.timestamp) > now + 5000) {
    return unverified('Health data is stale or incomplete');
  }
  // In SHADOW the general health endpoint returns a synthetic "not_live"
  // summary. Only the dedicated endpoint can attest to a clear switch.
  const summary = health.kill_switch;
  const live = health.trade_mode === 'LIVE';
  if (evidence.accountKillActive || !health.trade_mode || state.trade_mode !== health.trade_mode ||
      (evidence.streamMode && evidence.streamMode !== health.trade_mode) ||
      summary?.divergent !== false || summary.legacy_active !== false || summary.ready !== true ||
      summary.source !== (live ? 'kill_switch_manager' : 'not_live') ||
      summary.active_count !== (live ? state.active_count : 0)) {
    return unverified('Health and safety checks disagree');
  }
  if (status !== 'healthy' || health.ready === false || health.readiness?.blocking_count ||
      health.degraded_reasons?.length || (health.stream_worker_expected && !health.stream_worker_running)) {
    const reason = health.stream_worker_expected && !health.stream_worker_running
      ? 'Stream worker unavailable' : 'Operator readiness failed';
    return { status: 'blocked', title: 'Blocked', detail: healthReasons(health)[0] || reason };
  }
  if (!streamFresh) return unverified('Dashboard stream is stale or unavailable');
  if (!brokerSyncFresh(health, now)) {
    return unverified('Broker sync is stale or unavailable');
  }
  return { status: 'healthy', title: 'Healthy', detail: 'Kill switch clear' };
}
