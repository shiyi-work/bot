import type { BackofficeSession } from '#/api/backoffice-session';

import { createMemoryHistory, createRouter } from 'vue-router';

import { useAccessStore } from '@vben/stores';

import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createAccessMenus, loginDestination } from '#/router/access';
import { accessRoutes, routes } from '#/router/routes';
import { useAuthStore } from '#/store';

vi.mock('#/locales', () => ({ $t: (key: string) => key }));

const anonymous: BackofficeSession = {
  authenticated: false,
  capabilities: [],
  csrf_token: 'csrf-anonymous',
  local_access: false,
  user: null,
};
const operator: BackofficeSession = {
  ...anonymous,
  authenticated: true,
  capabilities: ['dashboard.read', 'bots.read', 'bots.operate', 'buttons.read'],
  csrf_token: 'csrf-operator',
  user: { id: '17', name: '运营测试', username: 'operator' },
};
const fetchSession = vi.fn<typeof fetch>();

beforeEach(() => {
  setActivePinia(createPinia());
  vi.stubGlobal('fetch', fetchSession);
});

afterEach(() => {
  fetchSession.mockReset();
  vi.unstubAllGlobals();
});

describe('后台 Django 会话', () => {
  it('清除旧持久化身份并用同源 CSRF 登录、读取权限和退出', async () => {
    const access = useAccessStore();
    access.setAccessToken('local-starter');
    access.setRefreshToken('legacy-token');
    access.setAccessCodes(['settings.manage']);
    fetchSession
      .mockResolvedValueOnce(Response.json(anonymous))
      .mockResolvedValueOnce(Response.json(operator))
      .mockResolvedValueOnce(
        Response.json({ ...operator, csrf_token: 'csrf-fresh' }),
      )
      .mockResolvedValueOnce(Response.json(anonymous));

    const auth = useAuthStore();
    expect(access.accessToken).toBeNull();
    expect(access.refreshToken).toBeNull();
    expect(auth.can('settings.manage')).toBe(false);
    await auth.refreshSession();
    expect(auth.canEnter).toBe(false);
    await auth.authLogin({
      password: 'synthetic-password',
      username: 'operator',
    });
    expect(auth.session?.user?.username).toBe('operator');
    expect(auth.can('bots.operate')).toBe(true);
    expect(auth.can('bots.manage')).toBe(false);
    await auth.logout();
    expect(auth.canEnter).toBe(false);
    expect(auth.can('bots.operate')).toBe(false);
    expect(access.accessCodes).toEqual([]);

    const calls = fetchSession.mock.calls;
    expect(calls.map(([, config]) => config?.method)).toEqual([
      'GET',
      'POST',
      'GET',
      'DELETE',
    ]);
    for (const [url, config] of calls) {
      expect(url).toBe('/api/backoffice/session/');
      expect(config?.credentials).toBe('same-origin');
      expect(config?.cache).toBe('no-store');
    }
    expect(new Headers(calls[1]?.[1]?.headers).get('X-CSRFToken')).toBe(
      'csrf-anonymous',
    );
    expect(new Headers(calls[3]?.[1]?.headers).get('X-CSRFToken')).toBe(
      'csrf-fresh',
    );
  });

  it('退出预读遇到模块故障时只用已有 CSRF 注销一次，不恢复旧权限', async () => {
    let refresh: Promise<BackofficeSession | null> | undefined;
    const auth = useAuthStore();
    fetchSession
      .mockResolvedValueOnce(Response.json(operator))
      .mockResolvedValueOnce(
        Response.json({ code: 'module_unavailable' }, { status: 503 }),
      )
      .mockImplementationOnce(async () => {
        await Promise.resolve();
        refresh = auth.refreshSession();
        expect(useAccessStore().accessCodes).toEqual([]);
        return Response.json(anonymous);
      });
    await auth.refreshSession();
    await Promise.all([auth.logout(), auth.logout()]);
    expect(await refresh).toEqual(anonymous);
    expect(fetchSession.mock.calls.map(([, init]) => init?.method)).toEqual([
      'GET',
      'GET',
      'DELETE',
    ]);
    const request = fetchSession.mock.calls[2]?.[1];
    expect(request?.credentials).toBe('same-origin');
    expect(new Headers(request?.headers).get('X-CSRFToken')).toBe(
      operator.csrf_token,
    );
    expect(auth.session).toEqual(anonymous);
    expect(auth.sessionError).toBe('');
  });

  it('模块故障时服务器拒绝旧 CSRF 必须报告退出失败，不重试', async () => {
    fetchSession
      .mockResolvedValueOnce(Response.json(operator))
      .mockResolvedValueOnce(
        Response.json({ code: 'module_unavailable' }, { status: 503 }),
      )
      .mockResolvedValueOnce(
        Response.json({ detail: 'CSRF 已过期' }, { status: 403 }),
      );
    const auth = useAuthStore();
    await auth.refreshSession();
    await expect(auth.logout()).rejects.toThrow('CSRF 已过期');
    expect(fetchSession).toHaveBeenCalledTimes(3);
    expect(auth.canEnter).toBe(false);
    expect(auth.logoutLoading).toBe(false);
  });

  it('仅有本机开发访问权限时不使用旧 CSRF 注销', async () => {
    fetchSession
      .mockResolvedValueOnce(Response.json({ ...anonymous, local_access: true }))
      .mockResolvedValueOnce(
        Response.json({ code: 'module_unavailable' }, { status: 503 }),
      );
    const auth = useAuthStore();
    await auth.refreshSession();
    await expect(auth.logout()).rejects.toThrow();
    expect(fetchSession).toHaveBeenCalledTimes(2);
    expect(auth.canEnter).toBe(false);
  });

  it.each([
    [503, 'other'],
    [403, 'module_unavailable'],
  ] as const)('预读返回 %i %s 时不使用旧 CSRF', async (status, code) => {
    fetchSession
      .mockResolvedValueOnce(Response.json(operator))
      .mockResolvedValueOnce(Response.json({ code }, { status }));
    const auth = useAuthStore();
    await auth.refreshSession();
    await expect(auth.logout()).rejects.toThrow();
    expect(fetchSession).toHaveBeenCalledTimes(2);
    expect(auth.canEnter).toBe(false);
  });

  it('服务器未授予开发访问时清除权限，忽略登录前较慢的响应', async () => {
    let finishRefresh: (response: Response) => void = () => {};
    fetchSession
      .mockResolvedValueOnce(Response.json(anonymous))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishRefresh = resolve;
          }),
      )
      .mockResolvedValueOnce(Response.json(operator))
      .mockResolvedValueOnce(Response.json(anonymous));

    const auth = useAuthStore();
    await auth.refreshSession();
    const stale = auth.refreshSession();
    await auth.authLogin({
      password: 'synthetic-password',
      username: 'operator',
    });
    finishRefresh(Response.json(anonymous));
    await stale;
    expect(auth.can('bots.operate')).toBe(true);
    await auth.refreshSession();
    expect(auth.canEnter).toBe(false);
    expect(auth.can('bots.read')).toBe(false);
  });
});

it('充值管理菜单和路由使用充值读取权限，审核权限不能单独打开页面', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  const readOnly = createAccessMenus(accessRoutes, router, [
    'dashboard.read',
    'logs.read',
    'tron.read',
  ]);
  const reviewer = createAccessMenus(accessRoutes, router, [
    'dashboard.read',
    'commerce.review',
    'commerce.recharges',
  ]);

  expect(readOnly.map((item) => item.path)).toEqual([
    '/admin/overview',
    '/admin/tron-addresses',
    '/admin/logs',
  ]);
  expect(reviewer.map((item) => item.path)).toEqual([
    '/admin/overview',
    '/admin/commerce',
  ]);
  expect(reviewer[1]?.children?.map((item) => item.path)).toEqual([
    '/admin/commerce/center',
    '/admin/commerce/recharges',
  ]);
  expect(createAccessMenus(accessRoutes, router, ['commerce.review'])).toEqual(
    [],
  );
  expect(router.resolve('/admin/commerce/recharges').meta).toMatchObject({
    authority: ['commerce.recharges'],
    title: '充值管理',
  });
  expect(router.resolve('/admin/releases').meta.authority).toEqual([
    'deployment.manage',
  ]);
});

it('订单系统复用原有直达链接，兼容本机查单和旧版员工超管会话', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  for (const capability of ['commerce.orders.read', 'commerce.orders']) {
    const [menu] = createAccessMenus(accessRoutes, router, [
      capability,
      'commerce.recharges',
    ]);
    expect(menu?.name).toBe('订单系统');
    expect(menu?.children?.map((item) => item.path)).toEqual([
      '/admin/commerce/center',
      '/admin/commerce/orders',
      '/admin/commerce/recharges',
    ]);
  }
  expect(router.resolve('/admin/commerce/orders').meta.authority).toEqual([
    'commerce.orders.read',
    'commerce.orders',
  ]);
});

it('订单用户列表保留订单与目录权限，受商城开关控制，忽略旧目录开关', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  const path = '/admin/commerce/users';
  const grants = ['commerce.orders', 'directory.read', 'bots.read'];
  const menu = (permissions: string[], disabled: string[] = []) =>
    createAccessMenus(accessRoutes, router, permissions, disabled)
      .find((item) => item.path === '/admin/commerce')
      ?.children?.some((item) => item.path === path) ?? false;
  expect(router.resolve(path).name).toBe('CommerceUsers');
  expect(menu(grants)).toBe(true);
  for (const permission of grants) {
    expect(menu(grants.filter((item) => item !== permission))).toBe(false);
  }
  expect(menu(grants, ['directory'])).toBe(true);
  expect(router.resolve(path).meta.title).toBe('订单用户');
  expect(menu(grants, ['commerce'])).toBe(false);
});

it('会话登录仅接收后台路由返回路径', () => {
  expect(loginDestination('/admin/telegram-buttons?bot=101')).toBe(
    '/admin/telegram-buttons?bot=101',
  );
  expect(loginDestination('//example.invalid')).toBe('/admin/overview');
  expect(loginDestination('https://example.invalid')).toBe('/admin/overview');
  expect(loginDestination('/auth/login')).toBe('/admin/overview');
});

it('资金处理只授予订阅异常待办，管理群需要超管且均遵守父级和订阅模块', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  const resolve = 'commerce.subscriptions.resolve';
  const cases = '/admin/commerce/subscription-cases';
  const group = '/admin/commerce/subscription-notifications';
  const visible = (permissions: string[], disabled: string[] = []) =>
    createAccessMenus(accessRoutes, router, permissions, disabled)
      .flatMap((item) => item.children ?? [])
      .map((item) => item.path);
  expect(visible([resolve])).toEqual([cases]);
  expect(visible(['commerce.orders', resolve])).toEqual(
    expect.arrayContaining([group, cases]),
  );
  for (const rights of [
    ['commerce.orders'],
    ['commerce.review'],
    ['bots.operate', 'commerce.subscriptions.read'],
  ]) {
    expect(visible(rights)).not.toContain(group);
    expect(visible(rights)).not.toContain(cases);
  }
  for (const key of ['subscriptions', 'commerce']) {
    const menus = visible(['commerce.orders', resolve], [key]);
    expect(menus).not.toContain(cases);
    expect(menus).not.toContain(group);
  }
});

it('商品管理与商品订阅各自按授权显示，商城审核权限不自动扩大', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  const children = (capabilities: string[]) =>
    createAccessMenus(accessRoutes, router, capabilities)
      .find((item) => item.path === '/admin/commerce')
      ?.children?.map((item) => item.path);
  expect(children(['commerce.products.manage'])).toEqual([
    '/admin/commerce/products',
  ]);
  expect(children(['commerce.subscriptions.read'])).toEqual([
    '/admin/commerce/subscriptions',
  ]);
  expect(children(['commerce.recharges', 'commerce.review'])).not.toContain(
    '/admin/commerce/products',
  );
  expect(children(['commerce.recharges', 'commerce.review'])).not.toContain(
    '/admin/commerce/subscriptions',
  );
});
