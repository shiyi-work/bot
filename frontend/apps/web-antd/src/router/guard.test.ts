import type { BackofficeSession } from '#/api/backoffice-session';

import { createApp, h, nextTick } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { useAccessStore } from '@vben/stores';

import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { useAuthStore } from '#/store';
import { moduleChangeKey, notifyModuleChange } from '#/store/module-change';

import { createRouterGuard } from './guard';
import { routes } from './routes';

const addInterceptor = vi.hoisted(() => vi.fn());
vi.mock(import('@vben/utils'), async (importOriginal) => ({
  ...(await importOriginal()),
  startProgress: vi.fn(),
  stopProgress: vi.fn(),
}));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));
vi.mock('#/api/request', () => ({
  requestClient: { addResponseInterceptor: addInterceptor },
}));
vi.mock('@vben/hooks', () => ({
  useWatermark: () => ({ destroyWatermark: vi.fn(), updateWatermark: vi.fn() }),
}));
vi.mock('@vben/layouts', () => ({
  BasicLayout: { render: () => h('main', [h(RouterView)]) },
  LockScreen: {},
  UserDropdown: {},
}));
vi.mock('@vben/common-ui', () => ({
  Fallback: {
    props: ['title', 'description'],
    template:
      '<section>{{ title || "无权访问" }} {{ description }}<slot name="action" /></section>',
  },
}));
// 真实布局只用消息组件提示退出失败，避免首次导航为此加载整个组件库。
vi.mock('ant-design-vue', () => ({ message: { error: vi.fn() } }));
vi.mock('#/layouts/auth.vue', () => ({ default: RouterView }));
vi.mock('#/views/_core/authentication/login.vue', () => ({
  default: { render: () => '后台登录' },
}));
vi.mock('#/views/telegram/tron-addresses/index.vue', () => ({
  default: { render: () => h('input', { placeholder: '新增地址' }) },
}));
vi.mock('#/views/telegram/bots/index.vue', () => ({
  default: { render: () => '机器人管理' },
}));
vi.mock('#/views/telegram/broadcasts/index.vue', () => ({
  default: { render: () => '核对待发群发' },
}));
vi.mock('#/views/telegram/commerce/subscription-cases.vue', () => ({
  default: { render: () => '订阅异常待办' },
}));

const session: BackofficeSession = {
  authenticated: true,
  capabilities: ['modules.manage', 'tron.read', 'bots.read'],
  csrf_token: 'test-csrf',
  local_access: false,
  disabled_modules: [],
  user: { id: '1', name: '测试管理员', username: 'operator' },
};
const tron = '/admin/tron-addresses';
const disabled = { ...session, disabled_modules: ['tron'] };
const readSession = vi.fn<typeof fetch>();
let unmount: (() => void) | undefined;

beforeEach(() => {
  vi.stubGlobal('fetch', readSession);
});
afterEach(() => {
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  readSession.mockReset();
  addInterceptor.mockClear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function mountPage(viewer: BackofficeSession, path = tron) {
  const pinia = createPinia();
  setActivePinia(pinia);
  const router = createRouter({ history: createMemoryHistory(), routes });
  createRouterGuard(router);
  readSession.mockResolvedValueOnce(Response.json(viewer));
  await router.push(path);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp({ render: () => h(RouterView) })
    .use(pinia)
    .use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return { router, host };
}

function restoreTab() {
  document.dispatchEvent(new Event('visibilitychange'));
}

function signalChange(key = moduleChangeKey) {
  window.dispatchEvent(new StorageEvent('storage', { key }));
}

it('本机调试超管可打开登录页切换员工，不因调试标记增加能力', async () => {
  const { router, host } = await mountPage(
    { ...session, local_debug_admin: true },
    '/auth/login',
  );
  expect(router.currentRoute.value.path).toBe('/auth/login');
  expect(host.textContent).toContain('后台登录');
  await router.push('/admin/staff');
  expect(router.currentRoute.value.path).toBe('/403');
});

function deferSession() {
  let resolve!: (response: Response) => void;
  readSession.mockImplementationOnce(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  return (viewer: BackofficeSession) => resolve(Response.json(viewer));
}

it('直达停用页面只传入路由名，解释模块停用并提供管理入口，重开后可以返回', async () => {
  const { host, router } = await mountPage(disabled, `${tron}?bot=123#edit`);
  expect(router.currentRoute.value.fullPath).toBe('/403?blocked=TronAddresses');
  expect(router.currentRoute.value.meta.title).toBe('页面访问提示');
  expect(host.textContent).toContain('“TRON 地址监控”模块已关闭');
  expect(host.querySelector('a[href="/admin/modules"]')).not.toBeNull();
  readSession.mockResolvedValueOnce(Response.json(session));
  restoreTab();
  await vi.waitFor(() => expect(host.textContent).toContain('页面已恢复访问'));
  expect(host.querySelector('a')?.getAttribute('href')).toBe(tron);
});

it('只读用户可见停用原因及联系管理员提示，无页面权限时不展示任何模块信息', async () => {
  const { host, router } = await mountPage({
    ...disabled,
    capabilities: ['tron.read'],
  });
  expect(host.textContent).toContain('请联系管理员');
  expect(host.querySelector('a[href="/admin/modules"]')).toBeNull();
  readSession.mockResolvedValueOnce(
    Response.json({ ...disabled, capabilities: ['modules.manage'] }),
  );
  restoreTab();
  await vi.waitFor(() => expect(host.textContent).toContain('无权访问'));
  expect(host.textContent).not.toContain('TRON');
  await router.push(tron);
  expect(router.currentRoute.value.fullPath).toBe('/403');
  for (const blocked of [
    'TronAddresses',
    'invalid',
    'FallbackNotFound',
    'TelegramBots',
  ]) {
    await router.push({ path: '/403', query: { blocked } });
    expect(host.textContent).toContain('无权访问');
    expect(host.textContent).not.toContain('模块管理');
  }
});

it.each([
  [
    '/admin/commerce/center',
    'commerce.recharges',
    ['recharge'],
    '可读取的订单来源均已关闭',
  ],
  [
    '/admin/commerce/orders',
    'commerce.orders',
    ['commerce', 'orders'],
    '“订单系统”模块已关闭',
  ],
  ['/admin/commerce/users', 'commerce.orders', ['commerce'], '无权访问'],
  [
    '/admin/broadcasts',
    'broadcasts.manage',
    ['telegram', 'broadcasts'],
    '核对待发群发',
  ],
  ['/admin/broadcasts', 'bots.read', ['broadcasts'], '无权访问'],
] as const)(
  '直达 %s 时区分父模块、可读来源与子页面权限',
  async (path, role, keys, expected) => {
    const { host } = await mountPage(
      { ...session, capabilities: [role], disabled_modules: [...keys] },
      path,
    );
    expect(host.textContent).toContain(expected);
  },
);

it('旧页面恢复时暂停交互、合并复查，停用后立即收回菜单和编辑页，卸载后不再读取', async () => {
  const { host, router } = await mountPage(session);
  expect(host.querySelector('input')).not.toBeNull();
  expect(useAccessStore().accessMenus.some((menu) => menu.path === tron)).toBe(
    true,
  );
  const finish = deferSession();
  restoreTab();
  restoreTab();
  expect(readSession).toHaveBeenCalledTimes(2);
  expect(host.querySelector('dialog')?.open).toBe(true);
  finish(disabled);
  await vi.waitFor(() =>
    expect(host.querySelector('dialog')?.open).toBe(false),
  );
  expect(router.currentRoute.value.fullPath).toBe('/403?blocked=TronAddresses');
  expect(host.textContent).toContain('模块已关闭');
  expect(host.querySelector('input')).toBeNull();
  expect(useAccessStore().accessMenus.some((menu) => menu.path === tron)).toBe(
    false,
  );
  unmount?.();
  unmount = undefined;
  restoreTab();
  expect(readSession).toHaveBeenCalledTimes(2);
});

it.each(['再次隐藏并恢复', '另一个窗口切换模块'])(
  '慢请求期间%s会在第一轮复查后重读，按最新结果关闭旧页面',
  async (event) => {
    const { host, router } = await mountPage(session);
    signalChange('other-key');
    expect(readSession).toHaveBeenCalledOnce();
    const first = deferSession();
    const second = deferSession();
    restoreTab();
    if (event === '再次隐藏并恢复') {
      const hidden = vi.spyOn(document, 'hidden', 'get');
      hidden.mockReturnValue(true);
      restoreTab();
      hidden.mockReturnValue(false);
      restoreTab();
    } else {
      signalChange();
    }
    expect(readSession).toHaveBeenCalledTimes(2);
    first(session);
    await vi.waitFor(() => expect(readSession).toHaveBeenCalledTimes(3));
    expect(host.querySelector('dialog')?.open).toBe(true);
    second(disabled);
    await vi.waitFor(() =>
      expect(host.querySelector('dialog')?.open).toBe(false),
    );
    expect(router.currentRoute.value.fullPath).toBe(
      '/403?blocked=TronAddresses',
    );
    expect(useAuthStore().resumeRevision).toBe(1);
    expect(host.querySelector('input')).toBeNull();
  },
);

it('同源通知仅写入随机标记，禁用本地存储不影响开关的保存结果', () => {
  const setItem = vi
    .spyOn(Storage.prototype, 'setItem')
    .mockImplementation(() => {});
  notifyModuleChange();
  notifyModuleChange();
  expect(setItem).toHaveBeenCalledTimes(2);
  for (const [key, value] of setItem.mock.calls) {
    expect(key).toBe(moduleChangeKey);
    expect(value).toMatch(/^[0-9a-f-]{36}$/u);
  }
  expect(setItem.mock.calls[0]?.[1]).not.toEqual(setItem.mock.calls[1]?.[1]);
  setItem.mockImplementation(() => {
    throw new Error('存储不可用');
  });
  expect(notifyModuleChange).not.toThrow();
});

it.each([401, 403])(
  '业务接口返回 %i 与恢复同步触发时仅核对一次会话',
  async (status) => {
    const { host } = await mountPage(session);
    const finish = deferSession();
    const error = { isAxiosError: true, response: { status } };
    const rejected = addInterceptor.mock.calls[0]?.[0].rejected as (
      reason: unknown,
    ) => Promise<never>;
    const result = rejected(error);
    restoreTab();
    await expect(result).rejects.toBe(error);
    expect(host.querySelector('dialog')?.open).toBe(true);
    finish(disabled);
    await vi.waitFor(() => expect(host.textContent).toContain('模块已关闭'));
    expect(readSession).toHaveBeenCalledTimes(2);
  },
);

it('业务接口已触发复查时收到跨窗口模块变更，不能按旧会话解除暂停', async () => {
  const { host, router } = await mountPage(session);
  const first = deferSession();
  const second = deferSession();
  const error = { isAxiosError: true, response: { status: 403 } };
  const rejected = addInterceptor.mock.calls[0]?.[0].rejected as (
    reason: unknown,
  ) => Promise<never>;
  await expect(rejected(error)).rejects.toBe(error);
  signalChange();
  expect(readSession).toHaveBeenCalledTimes(2);
  first(session);
  await vi.waitFor(() => expect(readSession).toHaveBeenCalledTimes(3));
  expect(host.querySelector('dialog')?.open).toBe(true);
  second(disabled);
  await vi.waitFor(() => expect(host.textContent).toContain('模块已关闭'));
  expect(router.currentRoute.value.fullPath).toBe('/403?blocked=TronAddresses');
  expect(useAuthStore().resumeRevision).toBe(1);
  expect(host.querySelector('input')).toBeNull();
});

it('异步组件加载期间模块被关闭，在实际进入前再次校验', async () => {
  const { host, router } = await mountPage(session, '/admin/telegram-bots');
  const render = vi.fn(() => '旧页面');
  let finish!: () => void;
  const load = vi.fn(
    () =>
      new Promise<{ render: typeof render }>((resolve) => {
        finish = () => resolve({ render });
      }),
  );
  router.addRoute('Root', {
    path: '/admin/slow',
    name: 'SlowRoute',
    meta: { title: '异步监控页', moduleKey: 'tron', authority: ['tron.read'] },
    component: load,
  });
  const navigation = router.push('/admin/slow');
  await vi.waitFor(() => expect(load).toHaveBeenCalledOnce());
  useAuthStore().setDisabledModules(['tron']);
  finish();
  await navigation;
  expect(host.textContent).toContain('“异步监控页”模块已关闭');
  expect(render).not.toHaveBeenCalled();
});

it('直接更新会话导致页面失权时隐藏旧数据，允许重新核对进入提示页', async () => {
  const { host, router } = await mountPage(session);
  readSession.mockResolvedValueOnce(Response.json(disabled));
  await useAuthStore().refreshSession();
  await nextTick();
  expect(host.querySelector('input')).toBeNull();
  expect(host.textContent).toContain('重新核对权限');
  readSession.mockResolvedValueOnce(Response.json(disabled));
  host.querySelector('button')?.click();
  await vi.waitFor(() => expect(host.textContent).toContain('模块已关闭'));
  expect(router.currentRoute.value.fullPath).toBe('/403?blocked=TronAddresses');
});

it('跳转失败保留复查提示，重试后收回页面并解释原因', async () => {
  const { host, router } = await mountPage(session);
  const removeGuard = router.beforeEach(
    (to) => to.name !== 'BackofficeForbidden',
  );
  readSession.mockResolvedValueOnce(Response.json(disabled));
  restoreTab();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('页面访问状态未能更新'),
  );
  expect(host.querySelector('dialog')?.open).toBe(true);
  expect(host.querySelector('input')).toBeNull();
  removeGuard();
  readSession.mockResolvedValueOnce(Response.json(disabled));
  host.querySelector<HTMLButtonElement>('dialog button')?.click();
  await vi.waitFor(() => expect(host.textContent).toContain('模块已关闭'));
  expect(host.querySelector('dialog')?.open).toBe(false);
});

it('缓存恢复保留同一身份的草稿，身份改变后清空旧数据', async () => {
  const { host } = await mountPage(session);
  const draft = host.querySelector('input');
  if (!draft) throw new Error('缺少模拟输入框');
  draft.value = '测试草稿';
  readSession.mockResolvedValueOnce(Response.json(session));
  window.dispatchEvent(
    Object.assign(new Event('pageshow'), { persisted: true }),
  );
  expect(host.querySelector('dialog')?.open).toBe(true);
  await vi.waitFor(() =>
    expect(host.querySelector('dialog')?.open).toBe(false),
  );
  expect(host.querySelector('input')?.value).toBe('测试草稿');
  readSession.mockResolvedValueOnce(
    Response.json({ ...session, user: { ...session.user, id: '2' } }),
  );
  restoreTab();
  await vi.waitFor(() =>
    expect(host.querySelector('dialog')?.open).toBe(false),
  );
  expect(host.querySelector('input')?.value).toBe('');
});

it('旧页面复查失败时收回权限和菜单并回到登录页', async () => {
  const { host, router } = await mountPage(session);
  readSession.mockRejectedValueOnce(new Error('offline'));
  restoreTab();
  await vi.waitFor(() =>
    expect(router.currentRoute.value.path).toBe(LOGIN_PATH),
  );
  await nextTick();
  expect(host.textContent).toContain('后台登录');
  expect(useAuthStore().canEnter).toBe(false);
  expect(useAccessStore().accessMenus).toHaveLength(0);
});

it('总览已关闭仍优先落在可用的机器人管理页', async () => {
  const { host, router } = await mountPage(
    { ...session, disabled_modules: ['dashboard'] },
    '/admin/overview',
  );
  expect(router.currentRoute.value.name).toBe('TelegramBots');
  expect(host.textContent).toContain('机器人管理');
});

it('仅持有资金处理权限时默认进入待办，禁止跳转管理群和其他订单', async () => {
  const { host, router } = await mountPage(
    { ...session, capabilities: ['commerce.subscriptions.resolve'] },
    '/admin/overview',
  );
  expect(router.currentRoute.value.name).toBe('SubscriptionCases');
  expect(host.textContent).toContain('订阅异常待办');
  for (const path of [
    'subscription-notifications',
    'orders',
    'users',
    'center',
  ]) {
    await router.push(`/admin/commerce/${path}`);
    expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
  }
});
