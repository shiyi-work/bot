import type { BackofficeSession } from '#/api/backoffice-session';
import type { CommerceRecharge } from '#/api/commerce-recharges';

import { createApp, h, nextTick } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { useAccessStore } from '@vben/stores';

import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { createRouterGuard } from '#/router/guard';
import { routes } from '#/router/routes';
import { useAuthStore } from '#/store';

import { button, click, input } from './commerce-test-helpers';

// 提前加载路由组件，避免把首次加载依赖的耗时计入交互测试。
import '#/views/_core/authentication/login.vue';
import './recharges.vue';

const request = vi.hoisted(() => vi.fn());
// 保留真实路由守卫，避免 NProgress 的动画定时器在测试 DOM 销毁后访问 document。
vi.mock(import('@vben/utils'), async (importOriginal) => ({
  ...(await importOriginal()),
  startProgress: vi.fn().mockResolvedValue(undefined),
  stopProgress: vi.fn().mockResolvedValue(undefined),
}));
vi.mock('#/api/request', () => ({
  requestClient: { instance: { request }, addResponseInterceptor: vi.fn() },
}));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));
vi.mock('#/layouts/basic.vue', () => ({ default: RouterView }));
vi.mock('#/layouts/auth.vue', () => ({ default: RouterView }));
vi.mock('#/views/_core/fallback/forbidden.vue', () => ({
  default: { render: () => '无权访问' },
}));

const anonymous: BackofficeSession = {
  authenticated: false,
  local_access: false,
  capabilities: [],
  csrf_token: 'csrf-anonymous',
  user: null,
};
const local: BackofficeSession = {
  ...anonymous,
  local_access: true,
  capabilities: ['dashboard.read', 'settings.manage', 'commerce.recharges'],
};
const reviewer: BackofficeSession = {
  authenticated: true,
  local_access: false,
  capabilities: ['dashboard.read', 'commerce.review', 'commerce.recharges'],
  csrf_token: 'csrf-reviewer',
  user: { id: '12', username: 'reviewer', name: '测试审核员' },
};
const withoutAccess: BackofficeSession = {
  ...reviewer,
  capabilities: ['dashboard.read'],
};
const bot = { id: 101, name: '合成机器人', telegram_bot_id: '12345' };
const legacy: CommerceRecharge = {
  amount: null,
  block_number: null,
  block_timestamp: null,
  bot: bot.id,
  bot_name: bot.name,
  created_at: '2026-12-13T16:00:00Z',
  credited_at: null,
  currency: '',
  display_status: '待审核',
  event_index: null,
  expected_amount: null,
  expires_at: null,
  is_automatic: false,
  notification: null,
  order_number: 'RCL123',
  receiving_address: `T${'a'.repeat(33)}`,
  requested_amount: null,
  reviewed_at: null,
  status: 'pending',
  telegram_bot_id: bot.telegram_bot_id,
  telegram_user_id: '9007199254740993',
  tx_id: 'b'.repeat(64),
};

const fetchSession = vi.fn<typeof fetch>();
const path = '/admin/commerce/recharges?bot=101';
let unmount: (() => void) | undefined;

async function mountPage(session: BackofficeSession) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const router = createRouter({ history: createMemoryHistory(), routes });
  createRouterGuard(router);
  fetchSession.mockResolvedValueOnce(Response.json(session));
  await router.push(path);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp({ render: () => h(RouterView) })
    .use(pinia)
    .use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return router;
}

function hasRechargeMenu() {
  return useAccessStore().accessMenus.some((menu) =>
    menu.children?.some((item) => item.path === '/admin/commerce/recharges'),
  );
}

beforeEach(() => {
  vi.stubGlobal('fetch', fetchSession);
  request.mockImplementation(({ url }) => {
    if (url === '/runtime-status/') {
      return {
        data: {
          active_recharges: 0,
          broadcast_ready: false,
          services: [],
          pending_messages: 0,
          recharge_ready: false,
          workers: [],
        },
      };
    }
    if (url === '/commerce/recharges/RCL123/') return { data: legacy };
    const results = url === '/commerce/recharge-bots/' ? [bot] : [legacy];
    return { data: { count: 1, results, next: null, previous: null } };
  });
});

afterEach(() => {
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  fetchSession.mockReset();
  request.mockReset();
  vi.unstubAllGlobals();
});

it('未启用调试超管时，本机受限身份可查历史但不可审核或配置收款', async () => {
  const router = await mountPage(local);
  expect(router.currentRoute.value.fullPath).toBe(path);
  expect(hasRechargeMenu()).toBe(true);
  await click('详情');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(legacy.tx_id),
  );
  expect(document.querySelector('input[type="password"]')).toBeNull();
  expect(document.body.textContent).not.toContain('登录');
  expect(button('审核到账申请')).toBeUndefined();
  expect(button('收款设置')).toBeUndefined();
  expect(fetchSession).toHaveBeenCalledTimes(1);
  expect(fetchSession.mock.calls[0]?.[1]?.method).toBe('GET');
  expect(document.body.textContent).toContain('链上充值核验未就绪');
  const queries = request.mock.calls.map(([query]) => query);
  expect(queries.filter((q) => q.url === '/runtime-status/')).toHaveLength(1);
  const orders = queries.filter((q) => q.url !== '/runtime-status/');
  expect(orders).toHaveLength(3);
  expect(orders[0]).toMatchObject({
    url: '/commerce/recharge-bots/',
    params: { id: 101 },
  });
  expect(orders[1]).toMatchObject({
    url: '/commerce/recharges/',
    params: { bot: 101 },
  });
  expect(orders[2]).toMatchObject({
    url: '/commerce/recharges/RCL123/',
    params: { bot: 101 },
  });
});

it('正式未登录直达时走统一登录页，成功后返回原链接且无需二次登录', async () => {
  const router = await mountPage(anonymous);
  expect(router.currentRoute.value.name).toBe('Login');
  expect(router.currentRoute.value.query.redirect).toBe(path);
  expect(request).not.toHaveBeenCalled();
  fetchSession.mockResolvedValueOnce(Response.json(reviewer));
  await input('用户名', 'reviewer');
  await input('密码', 'synthetic-password');
  await click('登录');
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(router.currentRoute.value.fullPath).toBe(path);
  expect(fetchSession).toHaveBeenCalledTimes(2);
  expect(document.querySelector('input[type="password"]')).toBeNull();
});

it('正式账号无读取权限时隐藏菜单，直达被拦截且不请求充值数据', async () => {
  const router = await mountPage(withoutAccess);
  expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
  expect(hasRechargeMenu()).toBe(false);
  expect(document.querySelector('input[type="password"]')).toBeNull();
  expect(request).not.toHaveBeenCalled();
});

it('撤销审核权限立即隐藏审核入口，撤销读取权限清空机器人、记录和详情', async () => {
  await mountPage(reviewer);
  await click('详情');
  await vi.waitFor(() => expect(button('审核到账申请')).toBeDefined());
  fetchSession.mockResolvedValueOnce(
    Response.json({
      ...reviewer,
      capabilities: ['dashboard.read', 'commerce.recharges'],
    }),
  );
  await useAuthStore().refreshSession();
  await nextTick();
  expect(button('审核到账申请')).toBeUndefined();
  expect(document.body.textContent).toContain(legacy.tx_id);
  fetchSession.mockResolvedValueOnce(Response.json(withoutAccess));
  await useAuthStore().refreshSession();
  await nextTick();
  expect(document.body.textContent).toContain('无权查看充值记录');
  expect(document.body.textContent).not.toContain(bot.name);
  expect(document.body.textContent).not.toContain(legacy.tx_id);
  expect(document.querySelector('table')).toBeNull();
  expect(document.querySelector('input[type="password"]')).toBeNull();
});
