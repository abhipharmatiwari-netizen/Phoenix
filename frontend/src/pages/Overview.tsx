import React, { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Link } from 'react-router-dom';
import { useAuth } from '../auth/AuthContext';
import {
  AdminService, createDashboardWebSocketUrl, DefaultService, getTenantId, KillSwitchService,
  OperatorHealthSummaryResponse, subscribeTenantId, TenantService,
} from '../client';
import { hasRequiredRole, Role } from '../lib/rbac';
import { brokerSyncFresh, overviewReadiness, SwitchSnapshot } from '../lib/overviewReadiness';
import ExecutionEvidence, { ExecutionReport } from '../components/health/ExecutionEvidence';
import LoadingSpinner from '../components/shared/LoadingSpinner';
import StatusBadge from '../components/shared/StatusBadge';
import { useWebSocket } from '../hooks/useWebSocket';
import { DashboardSnapshot } from '../types/dashboard';
import {
  classifyOperatorHealth,
  formatAge,
  healthReasons,
  isFreshTimestamp,
  statusClass,
} from '../lib/consoleUtils';

const Overview: React.FC = () => {
  const { user } = useAuth();
  const tenant = useSyncExternalStore(subscribeTenantId, getTenantId);
  const canRead = !!user && user.tenantIds !== undefined && hasRequiredRole(user.role, Role.OPERATOR);
  // Discard the previous tenant's in-flight reads and websocket snapshot together.
  return <TenantOverview key={JSON.stringify([tenant, user?.id, canRead])} tenant={tenant} canRead={canRead} />;
};

function TenantOverview({ tenant, canRead }: { tenant: string; canRead: boolean }) {
  const activeRead = useRef<symbol | null>(null);
  const [safety, setSafety] = useState<SwitchSnapshot | null>(null);
  const [, tick] = useState(0);
  const [diagnostics, setDiagnostics] = useState<{ health: OperatorHealthSummaryResponse; checkedAt: number } | null>(null);
  const healthEnvelope = diagnostics?.health;
  const [report, setReport] = useState<ExecutionReport | null>(null);
  const [strategyCount, setStrategyCount] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const websocketUrlFactory = useCallback(() => createDashboardWebSocketUrl('delta'), []);
  const { data: dashboardData, isStale: websocketStale } = useWebSocket(websocketUrlFactory);

  const load = useCallback(async () => {
    const id = Symbol();
    activeRead.current = id;
    const current = () => id === activeRead.current && tenant === getTenantId();
    const checkedAt = Date.now();
    setLoading(true);
    setError(null);
    // A slow or failed health/evidence request must never hide a confirmed trip.
    if (canRead) {
      KillSwitchService.getState().then(async state => {
        if (!current()) return;
        if (!state) return setSafety(null);
        setSafety({ state, checkedAt });
        if (tenant && Array.isArray(state.records) && state.records.some(r =>
          r?.scope === 'ACCOUNT' && (r.state === 'TRIPPED' || r.state === 'CLEAR_PENDING'))) {
          const result = await TenantService.listMyAccounts().catch(() => null);
          if (current() && result?.tenant_id === tenant && Array.isArray(result.accounts) &&
              result.accounts.every(a => typeof a?.broker_account_id === 'string' && a.broker_account_id.trim())) {
            setSafety({ state, checkedAt, accounts: result.accounts.map(a => a.broker_account_id) });
          }
        }
      }).catch(() => { if (current()) setSafety(null); });
    }
    try {
      const [health, strategies, evidence] = await Promise.all([
        DefaultService.getOperatorHealthSummary(),
        AdminService.getStrategies().catch(() => ({ strategies: {} })),
        AdminService.getExecutionEvidence().catch(() => null),
      ]);
      if (!current()) return;
      setReport(health.source === 'admin' ? evidence : null);
      setDiagnostics({ health, checkedAt });
      const rawStrategies = strategies.strategies;
      setStrategyCount(
        Array.isArray(rawStrategies)
          ? rawStrategies.length
          : rawStrategies && typeof rawStrategies === 'object'
            ? Object.keys(rawStrategies as Record<string, unknown>).length
            : 0,
      );
    } catch (err) {
      if (!current()) return;
      setDiagnostics(null);
      setReport(null);
      setError(err instanceof Error ? err.message : 'Failed to load overview');
    } finally {
      if (current()) setLoading(false);
    }
  }, [tenant, canRead]);

  useEffect(() => {
    load();
    const timer = window.setInterval(load, 30_000);
    // Expire stale indicators even if the stream and HTTP polling both stop.
    const clock = window.setInterval(() => tick(value => value + 1), 1000);
    return () => {
      activeRead.current = null;
      window.clearInterval(timer);
      window.clearInterval(clock);
    };
  }, [load]);

  const dashboard = isDashboardSnapshot(dashboardData) ? dashboardData : null;
  const health = healthEnvelope?.summary || null;
  const healthStatus = classifyOperatorHealth(health, healthEnvelope?.source || 'unavailable');
  const now = Date.now();
  const dashboardFresh = !!dashboard?.timestamp && !websocketStale &&
    isFreshTimestamp(dashboard.timestamp, 15_000, now) && Date.parse(dashboard.timestamp) <= now + 5000;
  // A fresh clear cannot reuse the previous poll's healthy diagnostics.
  const paired = diagnostics && diagnostics.checkedAt === safety?.checkedAt ? diagnostics.health : null;
  const verdict = overviewReadiness(safety, tenant, paired, dashboardFresh, now, {
    accountKillActive: report?.accounts?.some(a => a.kill_active),
    streamMode: dashboard?.trade_mode,
  });
  const brokersFresh = brokerSyncFresh(health, now);
  const syncAges = (health?.per_account_staleness || [])
    .map((item) => item?.last_sync_ts)
    .filter(Boolean) as string[];
  const newestSync = syncAges.sort().slice(-1)[0];
  const activeStrategies = useMemo(() => {
    const selected = dashboard?.strategy_selection || [];
    const all = new Set<string>();
    selected.forEach((item) => (item.selected_strategies || []).forEach((id) => all.add(id)));
    return all.size || strategyCount || 0;
  }, [dashboard, strategyCount]);
  const reasons = healthReasons(
    health,
    healthEnvelope?.source === 'public'
      ? 'Authenticated admin diagnostics unavailable; public summary is redacted.'
      : healthEnvelope?.admin_error,
  );
  if (verdict.status !== 'healthy' && !reasons.includes(verdict.detail)) reasons.unshift(verdict.detail);

  return (
    <div className="console-page">
      <div className="page-header">
        <div>
          <h1>Overview</h1>
          <p>Authenticated operator diagnostics fail closed. Unknown, stale, or public-only data is not healthy.</p>
        </div>
        <button className="secondary-button" type="button" onClick={load} disabled={loading}>
          Refresh
        </button>
      </div>

      <section className={`overview-verdict overview-verdict--${verdict.status}`} aria-label="Operator Readiness">
        <div className="overview-safety" role="status" aria-atomic="true">
          <i className="overview-light" aria-hidden="true" />
          <div>
            <span>Operator Readiness</span>
            <h2>{verdict.title}</h2>
            <p>{verdict.detail}</p>
          </div>
        </div>
        <div className="overview-actions">
          <span className={statusClass(verdict.status)}>
            {healthEnvelope?.source === 'admin' ? 'Admin source' : healthEnvelope?.source === 'public' ? 'Public fallback' : 'No source'}
          </span>
          {canRead && <Link to="/safety">View Safety</Link>}
        </div>
      </section>

      {error && <div className="notice notice--blocked">{error}</div>}
      {healthEnvelope?.source === 'public' && (
        <div className="notice notice--warning">
          Admin diagnostics are unavailable. The public summary proves reachability only and is not used as a healthy verdict.
        </div>
      )}
      {websocketStale && <div className="notice notice--warning">Dashboard stream is stale. Freshness-dependent fields are not healthy.</div>}

      {loading && !healthEnvelope ? (
        <LoadingSpinner />
      ) : (
        <>
          <div className="metric-grid">
            <Metric title="Operating Mode" value={health?.operating_mode || 'UNKNOWN'} status={health?.operating_mode ? 'ok' : 'unknown'} />
            <Metric title="Trade Mode" value={health?.trade_mode || dashboard?.trade_mode || 'UNKNOWN'} status={health?.trade_mode || dashboard?.trade_mode ? 'ok' : 'unknown'} />
            <Metric title="Readiness" value={verdict.status === 'healthy' ? 'Ready' : verdict.status === 'blocked' ? 'Blocked' : 'Unverified'} status={verdict.status === 'healthy' ? 'ok' : verdict.status === 'blocked' ? 'error' : 'unknown'} />
            <Metric title="Backend Health" value={health?.status || 'Unknown'} status={healthStatus === 'healthy' ? 'ok' : healthStatus === 'blocked' ? 'error' : 'unknown'} />
            <Metric title="Dashboard Freshness" value={dashboard?.timestamp ? formatAge(dashboard.timestamp) : 'Unknown'} status={dashboardFresh && !websocketStale ? 'ok' : 'error'} />
            <Metric title="Broker Sync Age" value={newestSync ? formatAge(newestSync) : 'Unknown'} status={brokersFresh ? 'ok' : newestSync ? 'error' : 'unknown'} />
            <Metric title="Active Strategies" value={String(activeStrategies)} status={activeStrategies > 0 ? 'ok' : 'unknown'} />
            <Metric title="Account Count" value={String(health?.tracked_account_count ?? 'Unknown')} status={health?.tracked_account_count ? 'ok' : 'unknown'} />
          </div>

          <ExecutionEvidence report={report} />

          <section className="evidence-panel">
            <h2>Block Reasons</h2>
            {reasons.length ? (
              <ul className="reason-list">
                {reasons.map((reason) => <li key={reason}>{reason}</li>)}
              </ul>
            ) : (
              <p>No block reasons returned by authenticated diagnostics.</p>
            )}
          </section>
        </>
      )}
    </div>
  );
}

function Metric({
  title,
  value,
  status,
}: {
  title: string;
  value: string;
  status: 'ok' | 'warning' | 'error' | 'unknown';
}) {
  return (
    <section className="metric-card">
      <span>{title}</span>
      <strong>{value}</strong>
      <StatusBadge status={status} />
    </section>
  );
}

function isDashboardSnapshot(value: unknown): value is DashboardSnapshot {
  return Boolean(value && typeof value === 'object' && 'timestamp' in value);
}

export default Overview;
