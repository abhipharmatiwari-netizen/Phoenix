import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ExecutionEvidence from './ExecutionEvidence';

const render = row => renderToStaticMarkup(<ExecutionEvidence report={{
  process_mode: 'SHADOW', observed_at: '2026-12-22T04:30:00Z', accounts: [row],
}} />);

test('shows the destination, published risk limits and exit reason', () => {
  const html = render({
    account_mode: 'SHADOW', destination: 'VIRTUAL', valuation: 'marked', realized: -1377.75,
    unrealized: 0, max_daily_loss: 10000, max_drawdown: 2500, oldest_quote_seconds: 0,
    decisions: { exit_request: { reason: 'POSITION_GIVEBACK_BREACH', at: '2026-12-22T04:30:00Z' } },
  });
  for (const value of ['VIRTUAL', '1,377.75', '10,000.00', '2,500.00', '0.00 s', 'POSITION GIVEBACK BREACH']) {
    expect(html).toContain(value);
  }
});

test('stale valuation hides cached total and open amounts', () => {
  const html = render({ valuation: 'stale_quote', unrealized: 333, total: 999, kill_active: true });
  expect(html).toContain('stale quote');
  expect(html).toContain('Kill switch active');
  expect(html).not.toContain('333.00');
  expect(html).not.toContain('999.00');
});

test('missing account evidence cannot become a flat status', () => {
  expect(renderToStaticMarkup(<ExecutionEvidence report={null} />)).toContain('unavailable');
});
