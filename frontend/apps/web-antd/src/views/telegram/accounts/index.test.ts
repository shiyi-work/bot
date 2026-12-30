import type { TelegramAccountLoginRuntimeStatus } from '#/api/telegram-accounts';

import { createApp, nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { button, click } from '../commerce/commerce-test-helpers';
import AccountPage from './index.vue';

const request = vi.hoisted(() => vi.fn());
const updateDisabled = vi.hoisted(() => vi.fn());
const manage = shallowRef(true);
const local = shallowRef(false);
const resumeRevision = shallowRef(0);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    disabledModules: ['lightsail'],
    can: (key: string) => key !== 'modules.manage' || manage.value,
    moduleEnabled: () => true,
    get session() {
      return local.value
        ? { authenticated: false, local_access: true, user: null }
        : { authenticated: true, local_access: false, user: { id: '1' } };
    },
    setDisabledModules: updateDisabled,
    get resumeRevision() {
      return resumeRevision.value;
    },
  }),
}));

const status = vi.fn();
const accounts = [
  { id: 1, label: '测试会话', status: 'logged_in' },
  { id: 2, label: '测试续登', status: 'code_sent' },
];
let unmount: () => void;

function runtime(enabled: boolean, version: number, configured = true) {
  const data: TelegramAccountLoginRuntimeStatus = {
    credentials_configured: configured,
    network_enabled: enabled,
    network_version: version,
    ready: enabled && configured,
  };
  return { data };
}

async function mount() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', alias: '/admin/settings', component: AccountPage },
      { path: LOGIN_PATH, component: { render: () => null } },
    ],
  });
  await router.push('/');
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(AccountPage).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  await vi.waitFor(() => expect(button('继续登录')).toBeDefined());
  return router;
}

function expectActionsDisabled(disabled: boolean) {
  for (const label of ['登录账号', '继续登录', '重新登录', '状态检查']) {
    expect(button(label)?.disabled, label).toBe(disabled);
  }
}

beforeEach(() => {
  manage.value = true;
  local.value = false;
  resumeRevision.value = 0;
  status.mockResolvedValue(runtime(false, 0));
  request.mockImplementation((config) => {
    switch (config.url) {
      case '/telegram-accounts/': {
        return { data: { count: accounts.length, results: accounts } };
      }
      case '/telegram-accounts/runtime-status/': {
        return status();
      }
      default: {
        throw new Error(`意外请求 ${config.url}`);
      }
    }
  });
});

afterEach(() => {
  unmount();
  document.body.replaceChildren();
  vi.resetAllMocks();
});

it('账号凭据就绪后可直接操作，不显示或请求额外网络开关', async () => {
  status.mockResolvedValue(runtime(true, 4));
  await mount();
  expectActionsDisabled(false);
  expect(document.querySelector('[role="switch"]')).toBeNull();
  expect(request.mock.calls.map(([call]) => call.url).toSorted()).toEqual([
    '/telegram-accounts/',
    '/telegram-accounts/runtime-status/',
  ]);
  expect(document.body.textContent).not.toContain('开关');
});

it('缺少凭据时保留本地管理，刷新后恢复登录', async () => {
  status.mockResolvedValue(runtime(true, 5, false));
  await mount();
  expectActionsDisabled(true);
  expect(button('删除')?.disabled).toBe(false);
  expect(document.body.textContent).toContain('API 凭据未就绪');
  status.mockResolvedValue(runtime(true, 5));
  await click('刷新');
  await vi.waitFor(() => expectActionsDisabled(false));
});

it.each([
  ['许可关闭仍标为就绪', { ...runtime(false, 7).data, ready: true }],
  ['凭据未配置仍标为就绪', { ...runtime(true, 7, false).data, ready: true }],
  ['版本为负数', runtime(true, -1).data],
  ['缺失版本', { ...runtime(true, 7).data, network_version: undefined }],
] as const)('登录状态%s时不允许网络操作，保留本地管理', async (_, data) => {
  status.mockResolvedValueOnce({ data });
  await mount();
  expectActionsDisabled(true);
  expect(document.body.textContent).toContain('未能读取登录状态');
  expect(document.querySelector('[role="switch"]')).toBeNull();
  expect(button('删除')?.disabled).toBe(false);
});

it('没有模块管理权限只能使用已开通的功能，状态读取失败时停止网络操作', async () => {
  manage.value = false;
  status.mockResolvedValueOnce(runtime(true, 2));
  await mount();
  expectActionsDisabled(false);
  status.mockRejectedValueOnce(new Error('内部异常'));
  await click('刷新');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('未能读取登录状态'),
  );
  expectActionsDisabled(true);
  expect(button('删除')?.disabled).toBe(false);
  expect(document.body.textContent).not.toContain('内部异常');
  status.mockResolvedValue(runtime(true, 2));
  await click('刷新');
  await vi.waitFor(() => expectActionsDisabled(false));
});

it('会话检查期间服务不可用，重新读取状态且不重试检查', async () => {
  status.mockResolvedValueOnce(runtime(true, 3));
  await mount();
  request.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 503, data: { detail: '账号登录与会话检查已关闭' } },
  });
  status.mockResolvedValue(runtime(false, 4));
  await click('状态检查');
  await vi.waitFor(() => expect(status).toHaveBeenCalledTimes(2));
  expectActionsDisabled(true);
  expect(request.mock.calls.filter(([call]) => call.method === 'POST')).toEqual(
    [[expect.objectContaining({ url: '/telegram-accounts/1/check/' })]],
  );
});

it('页面恢复时等待新凭据状态，旧响应不得覆盖新结果', async () => {
  let resolveStale!: (result: ReturnType<typeof runtime>) => void;
  const stale = new Promise<ReturnType<typeof runtime>>((resolve) => {
    resolveStale = resolve;
  });
  status
    .mockImplementationOnce(() => stale)
    .mockResolvedValueOnce(runtime(true, 8));
  await mount();
  expectActionsDisabled(true);
  resumeRevision.value++;
  await vi.waitFor(() => expectActionsDisabled(false));
  resolveStale(runtime(false, 7));
  // 让旧请求的异步链处理完毕，再检查 Vue 更新后的按钮状态。
  await new Promise((resolve) => setTimeout(resolve, 0));
  await nextTick();
  expectActionsDisabled(false);
});
