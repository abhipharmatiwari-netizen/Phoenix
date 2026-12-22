import 'whatwg-fetch';
import { clearAuthSession, AdminService, getStoredAuthToken, storeAuthSession } from './index';

function token(seconds) {
  return 'fixture.' + btoa(JSON.stringify({ exp: Math.floor(Date.now() / 1000) + seconds })) + '.fixture';
}

const reply = (status, body = {}) => ({ ok: status === 200, status, text: async () => JSON.stringify(body) });

beforeEach(() => {
  clearAuthSession();
  global.fetch = jest.fn();
});

afterEach(() => clearAuthSession());

test('two near-expiry polls renew once before either admin request', async () => {
  const next = token(3600);
  storeAuthSession(token(5));
  fetch.mockImplementation(async (url, options) => {
    if (url.endsWith('/auth/refresh')) {
      expect(options.credentials).toBe('include');
      return reply(200, { token: next });
    }
    expect(options.headers.get('Authorization')).toBe('Bearer ' + next);
    return reply(200);
  });
  await Promise.all([AdminService.getStrategies(), AdminService.getStrategies()]);
  expect(fetch.mock.calls.filter(([url]) => url.endsWith('/auth/refresh'))).toHaveLength(1);
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(getStoredAuthToken()).toBe(next);
});

test('failed refresh clears the session without polling protected data', async () => {
  storeAuthSession(token(-1));
  fetch.mockResolvedValue(reply(401));
  await expect(AdminService.getStrategies()).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(getStoredAuthToken()).toBeNull();
});

test('a late refresh response cannot restore a logged-out browser', async () => {
  storeAuthSession(token(5));
  fetch.mockImplementation(async () => {
    clearAuthSession();
    return reply(200, { token: token(3600) });
  });
  await expect(AdminService.getStrategies()).rejects.toThrow();
  expect(getStoredAuthToken()).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test('permission denial does not rotate the session or retry', async () => {
  const current = token(3600);
  storeAuthSession(current);
  fetch.mockResolvedValue(reply(403));
  await expect(AdminService.getStrategies()).rejects.toThrow();
  expect(getStoredAuthToken()).toBe(current);
  expect(fetch).toHaveBeenCalledTimes(1);
});

test('unexpected unauthorized response has a single retry', async () => {
  storeAuthSession(token(3600));
  fetch.mockResolvedValueOnce(reply(401)).mockResolvedValueOnce(reply(200, { token: token(7200) }))
    .mockResolvedValueOnce(reply(401));
  await expect(AdminService.getStrategies()).rejects.toThrow();
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(getStoredAuthToken()).toBeNull();
});
