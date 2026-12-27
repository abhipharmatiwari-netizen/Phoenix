import React from 'react';

type Decision = { reason: string; at: string };

type AccountEvidence = {
  account_mode?: string;
  destination?: string;
  valuation: string;
  assessed_at?: string;
  positions?: number;
  quote_source?: string;
  oldest_quote_seconds?: number | null;
  realized?: number;
  unrealized?: number;
  total?: number;
  realized_peak?: number;
  total_peak?: number;
  max_daily_loss?: number;
  max_drawdown?: number;
  kill_active?: boolean;
  decisions?: { rejection?: Decision; exit_request?: Decision };
};

export type ExecutionReport = {
  process_mode: string;
  observed_at: string;
  accounts: AccountEvidence[];
};

const amount = (value?: number) => typeof value === 'number' && Number.isFinite(value)
  ? value.toLocaleString('en-IN', { style: 'currency', currency: 'INR' }) : 'Unavailable';

function clock(value?: string) {
  if (!value || !Number.isFinite(Date.parse(value))) return 'Unavailable';
  return new Date(value).toLocaleString('en-IN', {
    timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  }) + ' IST';
}

function decision(event?: Decision) {
  return event ? event.reason.replace(/_/g, ' ') + ' · ' + clock(event.at) : 'None recorded';
}

export default function ExecutionEvidence({ report }: { report: ExecutionReport | null }) {
  if (!report?.accounts?.length) {
    return <div className="notice notice--warning">Execution evidence unavailable for the selected tenant.</div>;
  }
  return (
    <section className="evidence-panel" aria-label="Execution and risk">
      <h2>Execution and risk</h2>
      <p>Process {report.process_mode} · Snapshot {clock(report.observed_at)}</p>
      {report.accounts.map((row, i) => {
        const current = row.valuation === 'marked' || row.valuation === 'flat';
        const quote = row.quote_source === 'flat' ? 'No open positions'
          : row.quote_source === 'contract_ltp' ? 'Contract LTP' : 'Unavailable';
        return (
          <article className="execution-account" key={i}>
            <h3>Account {i + 1} · {row.account_mode || 'Unknown'} → {row.destination || 'Unverified'}</h3>
            {(!current || row.kill_active) && (
              <p className="notice notice--blocked">{row.kill_active ? 'Kill switch active. ' : ''}
                {!current && 'Current valuation unavailable.'}</p>
            )}
            <dl className="execution-values">
              <div><dt>Valuation</dt><dd>{row.valuation.replace(/_/g, ' ')}</dd></div>
              <div><dt>Quote source</dt><dd>{quote}</dd></div>
              <div><dt>Oldest quote at snapshot</dt><dd>{row.oldest_quote_seconds == null
                ? '—' : row.oldest_quote_seconds.toFixed(2) + ' s'}</dd></div>
              <div><dt>Risk update</dt><dd>{clock(row.assessed_at)}</dd></div>
              <div><dt>Realized P&amp;L</dt><dd>{amount(row.realized)}</dd></div>
              <div><dt>Open P&amp;L</dt><dd>{amount(current ? row.unrealized : undefined)}</dd></div>
              <div><dt>Total P&amp;L</dt><dd>{amount(current ? row.total : undefined)}</dd></div>
              <div><dt>Kill switch</dt><dd>{row.kill_active == null ? 'Unknown' : row.kill_active ? 'Active' : 'Inactive'}</dd></div>
              <div><dt>Realized peak</dt><dd>{amount(row.realized_peak)}</dd></div>
              <div><dt>Total peak</dt><dd>{amount(row.total_peak)}</dd></div>
              <div><dt>Daily loss limit</dt><dd>{amount(row.max_daily_loss)}</dd></div>
              <div><dt>Drawdown limit</dt><dd>{amount(row.max_drawdown)}</dd></div>
            </dl>
            <div className="execution-decisions">
              <span>Last rejection · {decision(row.decisions?.rejection)}</span>
              <span>Last exit request · {decision(row.decisions?.exit_request)}</span>
            </div>
          </article>
        );
      })}
      <small>Decision history begins at backend startup. Exit requests can precede fills.</small>
    </section>
  );
}
