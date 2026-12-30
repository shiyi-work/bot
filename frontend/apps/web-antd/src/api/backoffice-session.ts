export interface BackofficeUser {
  id: string;
  name: string;
  username: string;
}

export interface BackofficeSession {
  authenticated: boolean;
  can_manage_network_options?: boolean;
  capabilities: string[];
  csrf_token: string;
  disabled_modules?: string[];
  local_access: boolean;
  local_debug_admin?: boolean;
  user: BackofficeUser | null;
}

export interface BackofficeCredentials {
  password: string;
  username: string;
}

export class SessionModulesUnavailableError extends Error {
  override name = 'SessionModulesUnavailableError';
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

function isUser(value: unknown): value is BackofficeUser {
  return (
    isObject(value) &&
    typeof value.id === 'string' &&
    typeof value.name === 'string' &&
    typeof value.username === 'string'
  );
}

function isSession(value: unknown): value is BackofficeSession {
  return (
    isObject(value) &&
    typeof value.authenticated === 'boolean' &&
    typeof value.local_access === 'boolean' &&
    (value.can_manage_network_options === undefined ||
      typeof value.can_manage_network_options === 'boolean') &&
    (value.local_debug_admin === undefined ||
      typeof value.local_debug_admin === 'boolean') &&
    typeof value.csrf_token === 'string' &&
    value.csrf_token.length > 0 &&
    (value.user === null || isUser(value.user)) &&
    (value.disabled_modules === undefined ||
      (Array.isArray(value.disabled_modules) &&
        value.disabled_modules.every((key) => typeof key === 'string'))) &&
    Array.isArray(value.capabilities) &&
    value.capabilities.every((code) => typeof code === 'string')
  );
}

async function sessionRequest(
  method: 'DELETE' | 'GET' | 'POST',
  csrfToken?: string,
  credentials?: BackofficeCredentials,
) {
  const headers = new Headers({ Accept: 'application/json' });
  if (csrfToken) headers.set('X-CSRFToken', csrfToken);
  if (credentials) headers.set('Content-Type', 'application/json');

  const response = await fetch('/api/backoffice/session/', {
    body: credentials ? JSON.stringify(credentials) : undefined,
    cache: 'no-store',
    credentials: 'same-origin',
    headers,
    method,
    mode: 'same-origin',
    redirect: 'error',
    signal: AbortSignal.timeout(10_000),
  });
  const data: unknown = await response.json().catch(() => undefined);
  if (!response.ok) {
    const detail = isObject(data) ? data.detail : undefined;
    const message =
      typeof detail === 'string' && detail
        ? detail
        : '无法完成后台会话操作，请重试。';
    if (
      method === 'GET' &&
      response.status === 503 &&
      isObject(data) &&
      data.code === 'module_unavailable'
    ) {
      throw new SessionModulesUnavailableError(message);
    }
    throw new Error(message);
  }
  if (!isSession(data)) throw new Error('后台会话响应无效。');
  return data;
}

export function getBackofficeSession() {
  return sessionRequest('GET');
}

export function loginBackoffice(
  credentials: BackofficeCredentials,
  csrfToken: string,
) {
  return sessionRequest('POST', csrfToken, credentials);
}

export function logoutBackoffice(csrfToken: string) {
  return sessionRequest('DELETE', csrfToken);
}
