import { expect, Page, test } from '@playwright/test';

const NOW = '2026-07-02T01:00:00.000Z';

function b64url(value: unknown): string {
  return Buffer.from(JSON.stringify(value))
    .toString('base64url');
}

function unsignedJwt(role = 'admin'): string {
  const nowSeconds = Math.floor(Date.now() / 1000);
  return [
    b64url({ alg: 'none', typ: 'JWT' }),
    b64url({
      sub: 'operator-1',
      email: 'operator@example.com',
      role,
      iat: nowSeconds,
      exp: nowSeconds + 3600,
    }),
    'test',
  ].join('.');
}

async function installMockWebSocket(page: Page): Promise<void> {
  await page.addInitScript(() => {
    class MockDashboardWebSocket {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSING = 2;
      static CLOSED = 3;

      readyState = MockDashboardWebSocket.CONNECTING;
      onopen: ((event: Event) => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      onclose: ((event: CloseEvent) => void) | null = null;
      onerror: ((event: Event) => void) | null = null;

      constructor(public url: string, public protocols?: string | string[]) {
        window.setTimeout(() => {
          this.readyState = MockDashboardWebSocket.OPEN;
          this.onopen?.(new Event('open'));
          this.onmessage?.(new MessageEvent('message', {
            data: JSON.stringify({
              timestamp: new Date().toISOString(),
              trade_mode: localStorage.getItem('mock.trade_mode') || 'LIVE',
              pnl: { realized: 2500, open: 400, invalid_marks_count: 0 },
              strategy_selection: [{ selected_strategies: ['ema20'] }],
              instruments: [{ tick_time: new Date().toISOString() }],
            }),
          }));
        }, 10);
      }

      send() {}

      close() {
        this.readyState = MockDashboardWebSocket.CLOSED;
        this.onclose?.(new CloseEvent('close'));
      }
    }

    Object.defineProperty(window, 'WebSocket', {
      configurable: true,
      value: MockDashboardWebSocket,
    });
  });
}

async function routeConsoleApis(page: Page, counters: { adminSummaryHits: number }, role = 'admin'): Promise<void> {
  const token = unsignedJwt(role);
  const healthSummary = {
    timestamp: NOW,
    status: 'ok',
    service: 'phoenix',
    operating_mode: 'HUB_AUTHORITATIVE',
    trade_mode: 'LIVE',
    readiness: { ready: true, reason: null },
    schema_status: 'ok',
    stream_worker_expected: true,
    stream_worker_running: true,
    watchdog_running: true,
    tracked_account_count: 2,
    degraded_reasons: [],
    per_account_staleness: [
      {
        broker_account_id: 'A1',
        last_sync_ts: new Date().toISOString(),
        stale: false,
      },
    ],
    alerts: { firing_count: 0, firing_rules: [] },
  };

  await page.route('**/bff/admin/health/summary', async (route) => {
    const authorization = route.request().headers().authorization || '';
    if (!authorization.startsWith('Bearer ')) {
      await route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Missing Authorization header.' }),
      });
      return;
    }
    counters.adminSummaryHits += 1;
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(healthSummary),
    });
  });

  await page.route('**/health/summary', async (route) => {
    if (new URL(route.request().url()).pathname !== '/health/summary') {
      await route.fallback();
      return;
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        timestamp: NOW,
        status: 'ok',
        ready: true,
        service: 'phoenix',
        operating_mode: 'HUB_AUTHORITATIVE',
        trade_mode: 'LIVE',
        stream_worker_expected: true,
        stream_worker_running: true,
      }),
    });
  });

  await page.route('**/auth/refresh', async (route) => {
    await route.fulfill({
      status: 400,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'refresh_token is required' }),
    });
  });

  await page.route('**/auth/login', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        token,
        refresh_token: null,
        expires_in: 3600,
        user: {
          id: 'operator-1',
          email: 'operator@example.com',
          name: 'Operator',
          role,
        },
      }),
    });
  });

  await page.route('**/auth/me', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        id: 'operator-1',
        email: 'operator@example.com',
        name: 'Operator',
        role,
        tenant_ids: ['tenant-1'],
        broker_account_ids: ['A1'],
        can_access_all_tenants: role === 'admin',
      }),
    });
  });

  await page.route('**/auth/logout', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ message: 'ok' }),
    });
  });

  await page.route('**/bff/admin/dashboard/ws-ticket**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ticket: 'dashboard-ticket',
        expires_at: '2026-07-02T01:05:00Z',
        ttl_seconds: 300,
        mode: 'delta',
        path: '/ws/dashboard',
      }),
    });
  });

  await page.route('**/bff/admin/tenants', (route) => route.fulfill({
    json: { tenants: [{ tenant_id: 'tenant-1', name: 'First' }, { tenant_id: 'tenant-2', name: 'Second' }] },
  }));

  await page.route('**/bff/admin/execution-evidence', async (route) => {
    const headers = route.request().headers();
    if (!headers.authorization?.startsWith('Bearer ') || headers['x-tenant-id'] !== 'tenant-2') {
      await route.fulfill({ status: 403, json: { detail: 'Access denied' } });
      return;
    }
    await route.fulfill({ json: {
      process_mode: 'SHADOW',
      observed_at: new Date().toISOString(),
      accounts: [{
        account_mode: 'SHADOW', destination: 'VIRTUAL', valuation: 'stale_quote',
        quote_source: 'contract_ltp', kill_active: false,
      }],
    } });
  });

  await page.route('**/bff/admin/strategies', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ strategies: { ema20: true, delta_strangle: false } }),
    });
  });

  await page.route('**/bff/admin/audit**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ events: [], count: 0 }),
    });
  });

  await page.route('**/bff/admin/kill-switch/state', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        source: 'postgres',
        trade_mode: 'LIVE',
        active_count: 0,
        records: [
          {
            id: 1,
            scope: 'GLOBAL',
            scope_id: 'GLOBAL',
            state: 'INACTIVE',
            block_exits: false,
            tripped_at: null,
            tripped_by: null,
            trip_reason: null,
            cleared_at: null,
            cleared_by: null,
            clear_reason: null,
            clear_request_id: null,
            updated_at: NOW,
          },
        ],
        legacy_kill_switch: { active: false, reason: null, publisher_seen: true },
        divergence: {
          divergent: false,
          legacy_active: false,
          durable_global_active: false,
        },
      }),
    });
  });
}

async function loginToConsole(page: Page): Promise<void> {
  await page.goto('/login');
  await page.getByLabel('Email').fill('operator@example.com');
  await page.getByLabel('Password').fill('correct horse battery staple');
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
}

test.beforeEach(async ({ page }) => {
  await installMockWebSocket(page);
});

async function mockShadowOverview(page: Page) {
  await page.addInitScript(() => {
    localStorage.setItem('phoenix.tenant_id', 'tenant-1');
    localStorage.setItem('mock.trade_mode', 'SHADOW');
  });
  await routeConsoleApis(page, { adminSummaryHits: 0 });
  await page.route('**/bff/admin/health/summary', route => route.fulfill({ json: {
    timestamp: new Date().toISOString(), status: 'ok', trade_mode: 'SHADOW',
    readiness: { ready: true }, tracked_account_count: 1,
    per_account_staleness: [{ last_sync_ts: new Date().toISOString(), stale: false }],
    kill_switch: { source: 'not_live', ready: true, active_count: 0, divergent: false, legacy_active: false },
  } }));
  return page.getByRole('region', { name: 'Operator Readiness' });
}

function switchState(scope?: 'GLOBAL' | 'TENANT' | 'ACCOUNT', scopeId = 'GLOBAL') {
  return {
    source: 'kill_switch_manager', trade_mode: 'SHADOW', active_count: scope ? 1 : 0,
    records: scope ? [{ scope, scope_id: scopeId, state: 'TRIPPED', block_exits: scope !== 'GLOBAL' }] : [],
    legacy_kill_switch: { active: false, publisher_seen: true },
    divergence: { divergent: false, durable_global_active: scope === 'GLOBAL' },
  };
}

test('Overview tracks trips, failed reads and fresh clears without mutating safety', async ({ page }) => {
  const banner = await mockShadowOverview(page);
  let response = switchState('GLOBAL');
  let fail = false;
  const methods: string[] = [];
  await page.route('**/bff/admin/kill-switch/**', async route => {
    const request = route.request();
    methods.push(request.method());
    expect(request.headers().authorization).toMatch(/^Bearer /);
    await route.fulfill(fail ? { status: 503, json: {} } : { json: response });
  });
  await page.route('**/bff/tenant/me/accounts', route => route.fulfill({
    json: { tenant_id: 'tenant-1', accounts: [{ broker_account_id: 'A1' }] },
  }));
  await loginToConsole(page);
  const status = banner.getByRole('status');
  const lamp = banner.locator('.overview-light');
  const refresh = page.getByRole('button', { name: 'Refresh', exact: true });
  await expect(status).toContainText('Kill switch tripped');
  await expect(status).toContainText('Global · Entries blocked');
  await expect(banner).not.toContainText('Healthy');
  await expect(lamp).toHaveCSS('background-color', 'rgb(239, 68, 68)');
  await expect(banner.getByRole('link', { name: 'View Safety' })).toHaveAttribute('href', '/safety');
  await page.setViewportSize({ width: 390, height: 844 });
  response = switchState('ACCOUNT', 'A1');
  await refresh.click();
  await expect(status).toContainText('Account · Entries and exits blocked');
  await expect(lamp).toBeInViewport();
  expect(await banner.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  response = switchState();
  await refresh.click();
  await expect(status).toContainText('Healthy');
  await expect(lamp).toHaveCSS('background-color', 'rgb(34, 197, 94)');
  await expect(lamp).not.toHaveCSS('box-shadow', 'none');
  fail = true;
  await refresh.click();
  await expect(status).toContainText('Unverified');
  await expect(lamp).toHaveCSS('background-color', 'rgb(245, 158, 11)');
  fail = false;
  await refresh.click();
  await expect(status).toContainText('Healthy');
  expect([...new Set(methods)]).toEqual(['GET']);
});

test('Overview never requests privileged switch diagnostics for a viewer', async ({ page }) => {
  await routeConsoleApis(page, { adminSummaryHits: 0 }, 'viewer');
  let reads = 0;
  await page.route('**/bff/admin/kill-switch/**', route => {
    reads++;
    return route.fulfill({ status: 403, json: {} });
  });
  await loginToConsole(page);
  const banner = page.getByRole('region', { name: 'Operator Readiness' });
  await expect(banner).toContainText('Admin source');
  await expect(banner).toContainText('Unverified');
  await expect(banner.getByRole('link', { name: 'View Safety' })).toHaveCount(0);
  expect(reads).toBe(0);
});

test('Overview ignores a late clear from the previous tenant', async ({ page }) => {
  const banner = await mockShadowOverview(page);
  let release!: () => void;
  const delayed = new Promise<void>(resolve => { release = resolve; });
  let reads = 0;
  await page.route('**/bff/admin/kill-switch/state', async route => {
    const first = ++reads === 1;
    if (first) await delayed;
    await route.fulfill({ json: first ? switchState() : switchState('TENANT', 'tenant-2') });
  });
  await loginToConsole(page);
  await expect.poll(() => reads).toBe(1);
  await page.evaluate(() => {
    localStorage.setItem('phoenix.tenant_id', 'tenant-2');
    window.dispatchEvent(new StorageEvent('storage', { key: 'phoenix.tenant_id' }));
  });
  await expect(banner).toContainText('Selected tenant · Entries and exits blocked');
  await expect(page.getByRole('combobox', { name: 'Tenant' })).toHaveValue('tenant-2');
  const oldRead = page.waitForResponse('**/bff/admin/kill-switch/state');
  release();
  await (await oldRead).finished();
  await expect(banner).toContainText('Kill switch tripped');
  await expect(banner).not.toContainText('Healthy');
});

test('Overview expires a silent stream and detects a trip on the 30 second poll', async ({ page }) => {
  await page.clock.install();
  const banner = await mockShadowOverview(page);
  let response = switchState();
  await page.route('**/bff/admin/kill-switch/state', route => route.fulfill({ json: response }));
  await loginToConsole(page);
  await expect(banner).toContainText('Healthy');
  await page.clock.fastForward(17_000);
  await expect(banner).toContainText('Unverified');
  response = switchState('GLOBAL');
  await page.clock.fastForward(14_000);
  await expect(banner).toContainText('Kill switch tripped');
});

test('login page desktop', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 768 });
  const counters = { adminSummaryHits: 0 };
  await routeConsoleApis(page, counters);

  await page.goto('/login');

  await expect(page.getByRole('heading', { name: 'Phoenix' })).toBeVisible();
  await expect(page.getByText('Trading operations console')).toBeVisible();
  await expect(page.getByText('LIVE')).toBeVisible();
  await expect(page.locator('body')).not.toContainText('watchdog');
  await expect(page.locator('body')).not.toContainText('tracked_account_count');
  expect(counters.adminSummaryHits).toBe(0);
});

test('login page mobile portrait', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await routeConsoleApis(page, { adminSummaryHits: 0 });

  await page.goto('/login');

  await expect(page.getByRole('heading', { name: 'Phoenix' })).toBeVisible();
  await expect(page.getByLabel('Email')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible();
});

test('login page mobile landscape', async ({ page }) => {
  await page.setViewportSize({ width: 844, height: 390 });
  await routeConsoleApis(page, { adminSummaryHits: 0 });

  await page.goto('/login');

  await expect(page.getByRole('heading', { name: 'Phoenix' })).toBeVisible();
  await expect(page.getByLabel('Password')).toBeVisible();
  await expect(page.getByText('LIVE')).toBeVisible();
});

test('local dashboard launch signs in and the browser resumes the session on reload', async ({ page }) => {
  await routeConsoleApis(page, { adminSummaryHits: 0 });
  const ticket = '6'.repeat(64);
  let launches = 0;
  let restored = 0;

  await page.route('**/auth/refresh', async (route) => {
    const body = route.request().postDataJSON();
    if (body.launch_ticket) {
      expect(body.launch_ticket).toBe(ticket);
      expect(new URL(route.request().url()).hash).toBe('');
      expect(launches).toBe(0);
      launches++;
    } else {
      const cookie = await route.request().headerValue('cookie');
      if (!cookie?.includes('phoenix_refresh_token=browser-session')) {
        await route.fulfill({ status: 401, json: { detail: 'Invalid or expired refresh token' } });
        return;
      }
      restored++;
    }
    await route.fulfill({
      json: { token: unsignedJwt(), refresh_token: null, expires_in: 3600 },
      headers: { 'Set-Cookie': 'phoenix_refresh_token=browser-session; Path=/; HttpOnly; Secure; SameSite=Strict' },
    });
  });
  await page.route('**/auth/logout', (route) => route.fulfill({
    json: { message: 'Logged out successfully' },
    headers: { 'Set-Cookie': 'phoenix_refresh_token=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict' },
  }));

  await page.goto(`/login#launch=${ticket}`);
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
  expect(new URL(page.url()).hash).toBe('');

  await page.reload();
  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
  expect(launches).toBe(1);
  expect(restored).toBeGreaterThanOrEqual(1);

  const logout = page.waitForResponse('**/auth/logout');
  await page.getByRole('button', { name: 'Logout' }).click();
  await logout;
  await page.reload();
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible();
  expect(launches).toBe(1);
});

test('overview page mobile uses authenticated admin summary', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('phoenix.tenant_id', 'tenant-2'));
  await page.setViewportSize({ width: 390, height: 844 });
  const counters = { adminSummaryHits: 0 };
  await routeConsoleApis(page, counters);
  const adminSummary = page.waitForResponse((response) => (
    new URL(response.url()).pathname === '/bff/admin/health/summary'
    && response.status() === 200
  ));

  await loginToConsole(page);
  await adminSummary;

  await expect(page.getByRole('heading', { name: 'Overview' })).toBeVisible();
  await expect(page.getByText('Admin source').first()).toBeVisible();
  await expect(page.getByText('Operator Readiness')).toBeVisible();
  await expect(page.getByRole('combobox', { name: 'Tenant' })).toHaveValue('tenant-2');
  const evidence = page.getByRole('region', { name: 'Execution and risk' });
  await expect(evidence.getByRole('heading', { name: /SHADOW.*VIRTUAL/ })).toBeVisible();
  await expect(evidence.getByText('stale quote')).toBeVisible();
  await expect(evidence.getByText('Current valuation unavailable.')).toBeVisible();
  expect(counters.adminSummaryHits).toBeGreaterThan(0);
});

test('safety page mobile uses authenticated admin summary', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const counters = { adminSummaryHits: 0 };
  await routeConsoleApis(page, counters);

  await loginToConsole(page);
  await page.getByRole('button', { name: 'Open navigation' }).click();
  const adminSummary = page.waitForResponse((response) => (
    new URL(response.url()).pathname === '/bff/admin/health/summary'
    && response.status() === 200
  ));
  await page.getByRole('link', { name: 'Safety', exact: true }).click();
  await adminSummary;

  await expect(page.getByRole('heading', { name: 'Safety & Emergency Controls' })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Global Kill Switch' })).toBeVisible();
  await expect(page.getByText('INACTIVE').first()).toBeVisible();
  expect(counters.adminSummaryHits).toBeGreaterThan(0);
});
