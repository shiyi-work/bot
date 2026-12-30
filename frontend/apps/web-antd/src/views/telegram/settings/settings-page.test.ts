import type { VNode } from 'vue';

import { createApp, h, KeepAlive, nextTick, reactive } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { afterEach, expect, it, vi } from 'vitest';

import Settings from './index.vue';

const { connections, general, options, request, update } = vi.hoisted(() => ({
  connections: vi.fn(),
  general: vi.fn(),
  options: vi.fn(),
  request: vi.fn(),
  update: vi.fn(),
}));
const auth = reactive({
  can: vi.fn((_key: string) => true),
  moduleEnabled: vi.fn((_key: string) => true),
  refreshSession: vi.fn().mockResolvedValue(undefined),
  session: {
    authenticated: true,
    can_manage_network_options: true,
    local_access: false,
    user: { id: 'operator' },
  },
  settingsAllowed: true,
});
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/api/bot-settings', () => ({ getBotSettingsApi: general }));
vi.mock('#/router/guard', () => ({
  recheckAccess: () => auth.refreshSession(),
}));
vi.mock('#/store', () => ({ useAuthStore: () => auth }));
vi.mock('./runtime-connections.vue', () => ({
  default: { mounted: connections, render: () => h('div') },
}));
vi.mock('#/api/network-options', () => ({
  getNetworkOptionsApi: options,
  updateNetworkOptionApi: update,
}));

let unmount: (() => void) | undefined;
async function mount() {
  options.mockResolvedValue([
    { configured: true, host: 'mail.test', key: 'smtp', port: 465, version: 1 },
  ]);
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        component: Settings,
        name: 'TelegramBotSettings',
        path: '/admin/settings',
      },
      { component: { render: () => '其他页面' }, path: '/other' },
      { component: { render: () => '模块管理' }, path: '/admin/modules' },
      { component: { render: () => '管理员登录' }, path: '/auth/login' },
    ],
  });
  await router.push('/admin/settings?tab=network&context=keep');
  const app = createApp(() =>
    h(RouterView, null, {
      default: ({ Component }: { Component: VNode }) =>
        h(KeepAlive, null, () => Component),
    }),
  ).use(router);
  const host = document.createElement('div');
  document.body.append(host);
  app.mount(host);
  unmount = () => app.unmount();
  await vi.waitFor(() => expect(general).toHaveBeenCalled());
  await nextTick();
  return router;
}
afterEach(() => {
  unmount?.();
  unmount = undefined;
  auth.session.local_access = false;
  auth.session.can_manage_network_options = true;
  auth.session.user.id = 'operator';
  auth.settingsAllowed = true;
  auth.can.mockReset();
  auth.moduleEnabled.mockReset();
  vi.restoreAllMocks();
  vi.useRealTimers();
  request.mockReset();
  options.mockReset();
  update.mockReset();
  general.mockReset();
  connections.mockReset();
  auth.refreshSession.mockClear();
  document.body.replaceChildren();
});

function baseSettings() {
  return {
    telegram_api_id: '123',
    tron_api_key_previews: [],
    tron_api_url: 'https://example.com',
  };
}

it('旧书签直接显示运行设置，页面不提供联网开关，也不调用已移除的接口', async () => {
  general.mockResolvedValue(baseSettings());
  const router = await mount();
  const text = () => document.body.textContent;
  await vi.waitFor(() => expect(text()).toContain('Telegram API'));
  expect(text()).toContain('节点与通知参数');
  expect(text()).not.toContain('网络调用');
  expect(document.querySelector('[aria-label="运行设置分类"]')).toBeNull();
  expect(connections).toHaveBeenCalledOnce();
  auth.session.can_manage_network_options = false;
  await nextTick();
  expect(text()).not.toContain('节点与通知参数');
  await router.push('/other');
  await router.push('/admin/settings');
  expect(general).toHaveBeenCalledOnce();
  expect(request).not.toHaveBeenCalled();
});

it('仅在同时具备运行设置和模块管理权限时引导到模块管理核对扫块任务', async () => {
  const permissions = reactive(new Set(['settings.manage']));
  auth.can.mockImplementation((key) => permissions.has(key));
  general.mockResolvedValue(baseSettings());
  await mount();
  const hint = () =>
    document.querySelector('.settings-monitor-toggle')?.textContent;
  expect(hint()).toContain('仅控制定时资源采样');
  expect(hint()).not.toContain('模块管理');
  expect(hint()).toContain('请联系管理员核对扫块任务状态');

  permissions.add('modules.manage');
  await nextTick();
  expect(hint()).toContain('仅控制定时资源采样');
  expect(hint()).toContain('扫块任务状态可在模块管理中查看');
  expect(hint()).not.toContain('请联系管理员');

  permissions.delete('settings.manage');
  await nextTick();
  expect(hint()).not.toContain('模块管理');
  expect(hint()).toContain('请联系管理员核对扫块任务状态');
});

it('缓存路由离开时销毁 SMTP 草稿并取消读取，返回后重新加载且不自动提交', async () => {
  general.mockResolvedValue(baseSettings());
  const router = await mount();
  const edit = () =>
    document.querySelector<HTMLButtonElement>(
      'button[aria-label="编辑SMTP 邮件服务器"]',
    );
  const password = () =>
    document.querySelector<HTMLInputElement>('input[aria-label="SMTP 密码"]');
  await vi.waitFor(() => expect(edit()).not.toBeNull());
  edit()?.click();
  const field = await vi.waitFor(() => {
    const input = password();
    if (!input) throw new Error('SMTP 密码框未出现');
    return input;
  });
  field.value = 'synthetic-draft';
  field.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
  expect(field.value).toBe('synthetic-draft');
  await router.push('/other');
  await vi.waitFor(() => expect(password()).toBeNull());
  options.mockReturnValueOnce(new Promise(() => {}));
  await router.push('/admin/settings');
  await vi.waitFor(() => expect(options).toHaveBeenCalledTimes(2));
  const pending: AbortSignal = options.mock.calls[1]?.[0];
  expect(pending.aborted).toBe(false);
  await router.push('/other');
  await vi.waitFor(() => expect(pending.aborted).toBe(true));
  await router.push('/admin/settings');
  await vi.waitFor(() => expect(edit()).not.toBeNull());
  edit()?.click();
  await vi.waitFor(() => expect(password()?.value).toBe(''));
  expect(options).toHaveBeenCalledTimes(3);
  expect(general).toHaveBeenCalledOnce();
  expect(update).not.toHaveBeenCalled();
});

it.each(['恢复权限', '切换管理员'])(
  '缓存设置页在其他页面%s时不读取参数，返回后只刷新一次',
  async (change) => {
    general.mockResolvedValue(baseSettings());
    const router = await mount();
    await vi.waitFor(() => expect(options).toHaveBeenCalledTimes(1));
    await router.push('/other');
    await nextTick();
    if (change === '恢复权限') {
      auth.session.can_manage_network_options = false;
      await nextTick();
      auth.session.can_manage_network_options = true;
    } else {
      auth.session.user.id = 'other-admin';
    }
    await nextTick();
    expect(options).toHaveBeenCalledTimes(1);
    expect(document.body.textContent).not.toContain('节点与通知参数');
    await router.push('/admin/settings');
    await vi.waitFor(() => expect(options).toHaveBeenCalledTimes(2));
    await nextTick();
    expect(options).toHaveBeenCalledTimes(2);
    expect(document.body.textContent).toContain('节点与通知参数');
    expect(update).not.toHaveBeenCalled();
  },
);

it('在当前设置页切换管理员只发起一次新的参数读取', async () => {
  general.mockResolvedValue(baseSettings());
  await mount();
  await vi.waitFor(() => expect(options).toHaveBeenCalledTimes(1));
  auth.session.user.id = 'other-admin';
  await nextTick();
  expect(options).toHaveBeenCalledTimes(2);
  expect(update).not.toHaveBeenCalled();
});

it('切换到没有参数权限的员工时不再读取参数', async () => {
  general.mockResolvedValue(baseSettings());
  await mount();
  await vi.waitFor(() => expect(options).toHaveBeenCalledTimes(1));
  auth.session = {
    ...auth.session,
    can_manage_network_options: false,
    user: { id: 'reader' },
  };
  await nextTick();
  expect(options).toHaveBeenCalledTimes(1);
  expect(document.body.textContent).not.toContain('节点与通知参数');
  expect(update).not.toHaveBeenCalled();
});

it('会话标记仍在但失去设置权限时不读参数', async () => {
  general.mockResolvedValue(baseSettings());
  auth.can.mockImplementation((key) => key !== 'settings.manage');
  await mount();
  expect(options).not.toHaveBeenCalled();
  expect(document.body.textContent).not.toContain('节点与通知参数');
});

it('旧会话未授予参数管理权限时不展示编辑器，基础设置失败可重试', async () => {
  auth.session.can_manage_network_options = false;
  general
    .mockRejectedValueOnce(new Error('hidden'))
    .mockResolvedValueOnce(baseSettings());
  await mount();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('无法加载运行设置'),
  );
  const retry = [...document.querySelectorAll('button')].find(
    (button) => button.textContent?.replaceAll(/\s+/gu, '') === '重试',
  );
  expect(retry).toBeDefined();
  retry?.click();
  await vi.waitFor(() => expect(general).toHaveBeenCalledTimes(2));
  expect(document.body.textContent).not.toContain('节点与通知参数');
  expect(document.body.textContent).not.toContain('hidden');
});
