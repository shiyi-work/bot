import { createApp, nextTick, reactive } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { message } from 'ant-design-vue';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { BotApiError } from '#/api/bot-api-error';

import {
  button,
  choose,
  click,
  input,
} from '../commerce/commerce-test-helpers';
import BarkPage from './index.vue';

const api = vi.hoisted(() => ({
  getBarkDeviceApi: vi.fn(),
  getBarkRuntimeStatusApi: vi.fn(),
  getDirectoryBotsApi: vi.fn(),
  getTelegramUsersApi: vi.fn(),
  getUserNotificationSettingsApi: vi.fn(),
  updateBarkDeviceApi: vi.fn(),
}));
const operator = reactive({
  authenticated: true,
  canManage: true,
  accounts: true,
  user: { id: '1' },
});
vi.mock('#/api/bark-device', () => api);
vi.mock('#/api/telegram-directory', () => api);
vi.mock('#/api/request', () => ({ requestClient: {} }));
vi.mock('#/api/telegram-bots', () => ({
  getTelegramBotsApi: async () => ({ count: 0, results: [] }),
}));
vi.mock('#/api/private-notices', () => ({
  getPrivateNoticeOverviewApi: async () => ({ channels: [] }),
}));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: () => operator.canManage,
    moduleEnabled: (name: string) => name !== 'accounts' || operator.accounts,
    session: operator,
  }),
}));

const user = {
  bot: 101,
  bot_name: '主机器人',
  first_name: '用户甲',
  id: 18,
  is_bot: false,
  telegram_id: '9007199254740993',
};
const second = { ...user, first_name: '用户乙', id: 19, telegram_id: '123' };
const state = {
  bot: user.bot,
  bound: true,
  can_edit: true,
  enabled: true,
  masked_key: '••••••••1234',
  private_enabled: true,
  revision: 'v1',
  user: user.id,
};
const nextState = {
  ...state,
  enabled: false,
  masked_key: '••••••••4321',
  private_enabled: false,
  revision: 'v2',
};
const runtime = {
  account_network_enabled: true,
  listener_running: true,
  network_enabled: true,
  worker_running: true,
};
const draftKey = 'TestKey4321';
const page = (results: unknown[], next: null | string = null) => ({
  count: results.length,
  next,
  previous: null,
  results,
});
const editor = () =>
  document.querySelector<HTMLInputElement>('input[type="password"]');
let host: HTMLElement;
let unmount: (() => void) | undefined;

beforeEach(() => {
  operator.user.id = '1';
  operator.canManage = true;
  operator.authenticated = true;
  operator.accounts = true;
  api.getDirectoryBotsApi.mockResolvedValue(
    page([
      { id: 101, name: '主机器人' },
      { id: 102, name: '另一台' },
    ]),
  );
  api.getTelegramUsersApi.mockResolvedValue(
    page([
      user,
      second,
      { ...user, id: 20, is_bot: true, first_name: '机器人账号' },
      { ...user, bot: 102, id: 21, first_name: '其他目录' },
    ]),
  );
  api.getBarkDeviceApi.mockResolvedValue(state);
  api.getBarkRuntimeStatusApi.mockResolvedValue(runtime);
  api.getUserNotificationSettingsApi.mockResolvedValue({
    bark_content: { mode: 'private', pending: 'summary' },
    revision: 'initial',
    subscriptions: [],
    switches: { private: true },
  });
});
afterEach(() => {
  unmount?.();
  message.destroy();
  document.body.replaceChildren();
  vi.resetAllMocks();
});

function mount() {
  host = document.createElement('div');
  document.body.append(host);
  const app = createApp(BarkPage).use(
    createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', alias: '/admin/settings', component: BarkPage }],
    }),
  );
  app.mount(host);
  unmount = () => app.unmount();
}

async function selectUser() {
  mount();
  expect(api.getTelegramUsersApi).not.toHaveBeenCalled();
  await choose('选择机器人', '主机器人 · #101');
  await choose('选择用户', '用户甲 · 9007199254740993');
  await vi.waitFor(() => expect(api.getBarkDeviceApi).toHaveBeenCalled());
}

it('选人后只显示掩码，取消和保存后清空新密钥，写入绑定当前本地 ID', async () => {
  api.updateBarkDeviceApi.mockResolvedValue(nextState);
  await selectUser();
  expect(api.getTelegramUsersApi).toHaveBeenCalledWith({
    bot: 101,
    is_bot: false,
    page: 1,
    page_size: 20,
    search: '',
  });
  expect(api.getBarkDeviceApi).toHaveBeenCalledWith(
    18,
    101,
    expect.any(AbortSignal),
  );
  expect(document.body.textContent).not.toContain('机器人账号');
  expect(document.body.textContent).not.toContain('其他目录');
  expect(host.textContent).toContain(state.masked_key);
  expect(host.textContent).toContain('私聊提醒已授权');
  await click('修改设备密钥');
  expect(editor()?.value).toBe('');
  await input('新设备密钥', '   ');
  expect(button('保存密钥')?.disabled).toBe(true);
  await input('新设备密钥', draftKey);
  expect(host.textContent).not.toContain(draftKey);
  await click('取消');
  expect(editor()).toBeNull();
  expect(api.updateBarkDeviceApi).not.toHaveBeenCalled();
  await click('修改设备密钥');
  expect(editor()?.value).toBe('');
  await input('新设备密钥', draftKey);
  const save = button('保存密钥');
  if (!save) throw new Error('找不到保存密钥按钮');
  save.click();
  save.click();
  await vi.waitFor(() =>
    expect(host.textContent).toContain(nextState.masked_key),
  );
  expect(api.updateBarkDeviceApi).toHaveBeenCalledOnce();
  expect(api.updateBarkDeviceApi).toHaveBeenCalledWith(18, 101, {
    revision: 'v1',
    device_key: draftKey,
  });
  expect(host.textContent).toContain('设备推送已暂停');
  expect(host.textContent).toContain('/bark');
  expect(host.textContent).not.toContain(state.masked_key);
  expect(editor()).toBeNull();
});

it('从 Bark 页直接打开当前用户通知参数，身份改变会关闭弹窗并清空选择', async () => {
  await selectUser();
  await click('通知参数');
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '待本人确认',
    ),
  );
  expect(api.getUserNotificationSettingsApi).toHaveBeenCalledWith(
    18,
    101,
    expect.any(AbortSignal),
  );
  operator.user.id = '2';
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')).toBeNull(),
  );
  expect(button('通知参数')).toBeUndefined();
  expect(host.textContent).not.toContain(state.masked_key);
});

it('无私聊资格且未开启账号模块仍可管理通知类别和地址监听', async () => {
  operator.accounts = false;
  api.getBarkDeviceApi.mockRejectedValue(
    new BotApiError(404, 'private failure'),
  );
  await selectUser();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('先与当前机器人私聊'),
  );
  expect(button('设置设备密钥')).toBeUndefined();
  await click('通知参数');
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '地址监听',
    ),
  );
  expect(document.querySelector('.ant-modal')?.textContent).not.toContain(
    'Bark 私聊推送内容',
  );
});

it('切换用户后丢弃旧响应，切换机器人时清空用户和编辑框', async () => {
  let resolve!: (value: typeof state) => void;
  api.getBarkDeviceApi
    .mockReturnValueOnce(
      new Promise((done) => {
        resolve = done;
      }),
    )
    .mockResolvedValueOnce({ ...nextState, user: second.id });
  await selectUser();
  await choose('选择用户', '用户乙 · 123');
  await vi.waitFor(() =>
    expect(host.textContent).toContain(nextState.masked_key),
  );
  resolve(state);
  await nextTick();
  expect(host.textContent).not.toContain(state.masked_key);
  expect(api.getBarkDeviceApi.mock.calls[0]?.[2].aborted).toBe(true);
  await click('修改设备密钥');
  await input('新设备密钥', draftKey);
  await choose('选择机器人', '另一台 · #102');
  expect(host.textContent).not.toContain(nextState.masked_key);
  expect(button('通知参数')).toBeUndefined();
  expect(editor()).toBeNull();
  expect(api.updateBarkDeviceApi).not.toHaveBeenCalled();
});

it('用户搜索按机器人分页，只能选择当前机器人的真人记录', async () => {
  api.getTelegramUsersApi.mockImplementation(({ page: current, search }) =>
    Promise.resolve(
      search === '用户' && current === 2
        ? page([second])
        : page(
            [
              user,
              { ...user, id: 22, is_bot: true, first_name: '机器人账号' },
              { ...second, bot: 202, first_name: '其他目录' },
            ],
            '/api/users/?page=2',
          ),
    ),
  );
  mount();
  await choose('选择机器人', '主机器人 · #101');
  const select = host
    .querySelector('[aria-label="选择用户"]')
    ?.closest('.ant-select');
  if (!select) throw new Error('找不到选择用户控件');
  select
    .querySelector('.ant-select-selector')
    ?.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  await vi.waitFor(() => expect(document.body.textContent).toContain('用户甲'));
  expect(document.body.textContent).not.toContain('机器人账号');
  expect(document.body.textContent).not.toContain('其他目录');
  const search = select.querySelector('input');
  if (!search) throw new Error('找不到用户搜索输入框');
  search.value = '用户';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  await vi.waitFor(() =>
    expect(api.getTelegramUsersApi).toHaveBeenCalledWith(
      expect.objectContaining({ bot: 101, search: '用户', page: 1 }),
    ),
  );
  await click('加载更多');
  await vi.waitFor(() => expect(document.body.textContent).toContain('用户乙'));
  expect(api.getTelegramUsersApi).toHaveBeenLastCalledWith(
    expect.objectContaining({ bot: 101, search: '用户', page: 2 }),
  );
  const secondOption = [
    ...document.querySelectorAll<HTMLElement>('.ant-select-item-option'),
  ].find((item) => item.textContent?.includes('用户乙'));
  if (!secondOption) throw new Error('找不到用户乙');
  secondOption.click();
  await vi.waitFor(() =>
    expect(api.getBarkDeviceApi).toHaveBeenCalledWith(
      19,
      101,
      expect.any(AbortSignal),
    ),
  );
});

it('保存密钥后切换用户，原操作回包不会污染当前用户或错误提示', async () => {
  let resolve!: (value: typeof nextState) => void;
  api.updateBarkDeviceApi.mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  api.getBarkDeviceApi.mockResolvedValueOnce(state).mockResolvedValueOnce({
    ...state,
    user: second.id,
    masked_key: '••••••••1235',
  });
  await selectUser();
  await click('修改设备密钥');
  await input('新设备密钥', draftKey);
  await click('保存密钥');
  await choose('选择用户', '用户乙 · 123');
  await vi.waitFor(() => expect(host.textContent).toContain('••••••••1235'));
  resolve(nextState);
  await nextTick();
  expect(host.textContent).not.toContain(nextState.masked_key);
  expect(document.body.textContent).not.toContain('密钥已保存');
  expect(editor()).toBeNull();
});

it('未绑定时可设置，权限撤销后不保留密钥输入或旧选择', async () => {
  api.getBarkDeviceApi.mockResolvedValueOnce({
    ...state,
    bound: false,
    masked_key: null,
    enabled: false,
  });
  await selectUser();
  await click('设置设备密钥');
  await input('新设备密钥', draftKey);
  operator.canManage = false;
  await nextTick();
  expect(editor()).toBeNull();
  expect(host.textContent).not.toContain(user.telegram_id);
  operator.canManage = true;
  await nextTick();
  expect(button('设置设备密钥')).toBeUndefined();
  expect(api.updateBarkDeviceApi).not.toHaveBeenCalled();
});

it('网络关闭后保留绑定和授权，清除编辑草稿，重新开启后复核能否编辑', async () => {
  await selectUser();
  await click('修改设备密钥');
  await input('新设备密钥', draftKey);
  api.getBarkRuntimeStatusApi.mockResolvedValueOnce({
    ...runtime,
    network_enabled: false,
  });
  await click('刷新状态');
  await vi.waitFor(() =>
    expect(host.textContent).toContain('个人投递暂不可用'),
  );
  expect(editor()).toBeNull();
  expect(button('修改设备密钥')).toBeUndefined();
  expect(host.textContent).toContain(state.masked_key);
  expect(host.textContent).toContain('私聊提醒已授权');
  expect(host.textContent).not.toContain('个人投递运行中');
  expect(host.textContent).not.toContain('私聊监听运行中');
  expect(host.textContent).not.toContain('仅登录的员工超级管理员');
  expect(button('通知参数')).toBeTruthy();
  await click('刷新状态');
  await vi.waitFor(() => expect(button('修改设备密钥')).toBeTruthy());
  await click('修改设备密钥');
  expect(editor()?.value).toBe('');
  expect(api.updateBarkDeviceApi).not.toHaveBeenCalled();
});

it('停网时设备只读，网络恢复后重新读取服务端权限', async () => {
  api.getBarkRuntimeStatusApi.mockResolvedValueOnce({
    ...runtime,
    network_enabled: false,
  });
  api.getBarkDeviceApi.mockResolvedValueOnce({ ...state, can_edit: false });
  await selectUser();
  expect(button('修改设备密钥')).toBeUndefined();
  expect(host.textContent).toContain('Bark 服务暂不可用');
  expect(host.textContent).not.toContain('仅登录的员工超级管理员');
  await click('刷新状态');
  await vi.waitFor(() => expect(button('修改设备密钥')).toBeTruthy());
  expect(api.getBarkDeviceApi).toHaveBeenCalledTimes(2);
});

it('运行状态读取失败后丢弃草稿，恢复时复核权限，持续开启时不重复读取', async () => {
  await selectUser();
  await click('修改设备密钥');
  await input('新设备密钥', draftKey);
  api.getBarkRuntimeStatusApi.mockRejectedValueOnce(new Error('timeout'));
  await click('刷新状态');
  await vi.waitFor(() =>
    expect(host.textContent).toContain('个人 Bark 推送状态不可用'),
  );
  expect(editor()).toBeNull();
  await click('刷新状态');
  await click('修改设备密钥');
  expect(editor()?.value).toBe('');
  expect(api.getBarkDeviceApi).toHaveBeenCalledTimes(2);
  await click('刷新状态');
  await vi.waitFor(() => expect(host.textContent).toContain('个人投递运行中'));
  expect(api.getBarkDeviceApi).toHaveBeenCalledTimes(2);
  expect(api.updateBarkDeviceApi).not.toHaveBeenCalled();
});

it.each(['已载入', '读取中', '保存中'])(
  '设备%s时关网再开启，旧权限和迟到的响应不能恢复编辑',
  async (phase) => {
    let finish: (() => void) | undefined;
    if (phase !== '已载入') {
      const request =
        phase === '读取中' ? api.getBarkDeviceApi : api.updateBarkDeviceApi;
      request.mockReturnValueOnce(
        new Promise((resolve) => {
          finish = () => resolve(state);
        }),
      );
    }
    await selectUser();
    if (phase !== '读取中') {
      await click('修改设备密钥');
      await input('新设备密钥', draftKey);
      if (phase === '保存中') await click('保存密钥');
    }
    api.getBarkRuntimeStatusApi.mockResolvedValueOnce({
      ...runtime,
      network_enabled: false,
    });
    await click('刷新状态');
    await vi.waitFor(() =>
      expect(host.textContent).toContain('个人投递暂不可用'),
    );
    expect(editor()).toBeNull();
    api.getBarkDeviceApi.mockResolvedValue({ ...nextState, can_edit: false });
    await click('刷新状态');
    await vi.waitFor(() =>
      expect(host.textContent).toContain('个人投递运行中'),
    );
    expect(button('修改设备密钥')).toBeUndefined();
    finish?.();
    await vi.waitFor(() =>
      expect(host.textContent).toContain(nextState.masked_key),
    );
    expect(api.getBarkDeviceApi).toHaveBeenCalledTimes(2);
    expect(button('修改设备密钥')).toBeUndefined();
    expect(api.updateBarkDeviceApi).toHaveBeenCalledTimes(
      phase === '保存中' ? 1 : 0,
    );
  },
);

it.each(['local', 'read-only'])(
  '会话或服务端不允许编辑时仅显示脱敏值（%s）',
  async (permission) => {
    operator.authenticated = permission !== 'local';
    api.getBarkDeviceApi.mockResolvedValueOnce({
      ...state,
      can_edit: permission !== 'read-only',
    });
    await selectUser();
    await vi.waitFor(() =>
      expect(host.textContent).toContain(state.masked_key),
    );
    expect(button('修改设备密钥')).toBeUndefined();
    expect(button('通知参数')).toBeTruthy();
  },
);

it('版本冲突不回显输入和错误原文，手动回读后使用新版本', async () => {
  api.updateBarkDeviceApi.mockRejectedValueOnce(new BotApiError(409, draftKey));
  api.getBarkDeviceApi
    .mockResolvedValueOnce(state)
    .mockResolvedValueOnce(nextState);
  await selectUser();
  await click('修改设备密钥');
  await input('新设备密钥', draftKey);
  await click('保存密钥');
  await vi.waitFor(() =>
    expect(host.textContent).toContain('设备或机器人身份已变化'),
  );
  expect(document.body.textContent).not.toContain(draftKey);
  expect(editor()).toBeNull();
  await click('重新加载');
  await vi.waitFor(() =>
    expect(host.textContent).toContain(nextState.masked_key),
  );
  expect(api.updateBarkDeviceApi).toHaveBeenCalledOnce();
  await click('修改设备密钥');
  expect(editor()?.value).toBe('');
});
