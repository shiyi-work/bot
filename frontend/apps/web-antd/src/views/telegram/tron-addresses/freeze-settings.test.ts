import type { FreezeSettings } from '#/api/tron-freeze';

import { createApp, nextTick, ref, shallowRef } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { afterEach, assert, beforeEach, expect, it, vi } from 'vitest';

import { button, choose, click } from '../commerce/commerce-test-helpers';
import TronAddresses from './index.vue';

const api = vi.hoisted(() => ({
  request: vi.fn(),
  get: vi.fn(),
}));
const permissions = ref(new Set<string>());
const accountsEnabled = shallowRef(true);
const tronEnabled = shallowRef(true);
const session = ref({
  authenticated: true,
  can_manage_network_options: false,
  user: { id: '1' },
});
vi.mock('#/api/request', () => ({
  requestClient: { get: api.get, instance: { request: api.request } },
}));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (name: string) => permissions.value.has(name),
    moduleEnabled: (key: string) =>
      (key !== 'tron' || tronEnabled.value) &&
      (key !== 'accounts' || accountsEnabled.value),
    session: session.value,
  }),
}));

const path = '/tron/freeze-settings/';
const address = `T${'X'.repeat(33)}`;
const group = {
  id: 6,
  bot_name: '测试机器人',
  title: '通知群',
  chat_id: '-1001234567890123456',
};
const sources: FreezeSettings = {
  version: 'a'.repeat(64),
  pending_enabled: false,
  pending_available: false,
  sentinel_account: null,
  sentinel_available: false,
  accounts: [{ id: 4, name: '@test' }],
  groups: [group],
  broadcasts: [],
  broadcast_available: false,
};
const enabled = {
  ...sources,
  pending_enabled: true,
  sentinel_account: 4,
  version: 'b'.repeat(64),
};
const title = 'TRONSentinel 采集账号';
let unmount: () => void;

async function mountPage(url = '/?tab=freeze') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: TronAddresses },
      { path: '/admin/settings', component: { template: '<div />' } },
    ],
  });
  await router.push(url);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(TronAddresses).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  await nextTick();
  return router;
}

function toggle() {
  const el = document.querySelector<HTMLButtonElement>(
    '[aria-label="待打包交易池监控"]',
  );
  assert(el);
  el.click();
}

beforeEach(() => {
  permissions.value = new Set([
    'accounts.manage',
    'modules.manage',
    'settings.manage',
    'tron.manage',
    'tron.operate',
    'tron.read',
  ]);
  accountsEnabled.value = true;
  tronEnabled.value = true;
  session.value.authenticated = true;
  session.value.can_manage_network_options = false;
  api.get.mockResolvedValue({ results: [], count: 0 });
  api.request.mockResolvedValue({ data: sources });
});
afterEach(() => {
  unmount();
  document.body.replaceChildren();
  vi.resetAllMocks();
});

it('只有运行设置管理员能查看预警配置、加载接口和提交', async () => {
  permissions.value.delete('settings.manage');
  await mountPage();
  expect(document.body.textContent).not.toContain('冻结预警设置');
  expect(api.request).not.toHaveBeenCalled();
  permissions.value.add('settings.manage');
  await vi.waitFor(() => expect(button('保存预警来源')).toBeDefined());
  toggle();
  await nextTick();
  const save = button('保存预警来源');
  assert(save);
  permissions.value.delete('settings.manage');
  save.click();
  await nextTick();
  expect(api.request).toHaveBeenCalledTimes(1);
  expect(document.body.textContent).not.toContain('冻结预警设置');
});

it('仅能查看地址和管理冻结设置时，模块启用、采集与投递指引随授权变化', async () => {
  permissions.value = new Set(['settings.manage', 'tron.read']);
  accountsEnabled.value = false;
  await mountPage();
  await vi.waitFor(() => expect(button('保存预警来源')).toBeDefined());
  const text = () => document.querySelector('.freeze-settings')?.textContent;
  const expectLimited = () => {
    expect(text()).toContain('可提前保存配置');
    expect(text()).not.toContain('模块管理');
    expect(text()).toContain('请联系管理员启用 Telegram 账号');
    expect(text()).toContain('请联系管理员核对冻结预警采集进程的运行状态');
    expect(text()).toContain('请联系管理员核对机器人轮询与投递');
    expect(text()).toContain('TRON 通知投递进程');
  };
  expectLimited();

  permissions.value.add('modules.manage');
  await nextTick();
  expect(text()).toContain('请在模块管理中启用 Telegram 账号');
  expect(text()).toContain('请在模块管理中核对冻结预警采集进程的运行状态');
  expect(text()).toContain('请在模块管理中核对机器人轮询与投递');

  permissions.value.delete('modules.manage');
  await nextTick();
  expectLimited();
  expect(api.request).toHaveBeenCalledOnce();
});

it('只有账号模块可用且具备账号管理权限时才引导登录 Telegram 账号', async () => {
  permissions.value = new Set(['settings.manage', 'tron.read']);
  api.request.mockResolvedValue({
    data: { ...sources, accounts: [], sentinel_available: true },
  });
  await mountPage();
  const text = () => document.querySelector('.freeze-settings')?.textContent;
  await vi.waitFor(() => expect(text()).toContain('暂无可用账号'));
  expect(text()).not.toContain('在「Telegram 账号」中登录');
  expect(text()).toContain('请联系管理员登录 Telegram 账号');

  permissions.value.add('accounts.manage');
  await nextTick();
  expect(text()).toContain('请先在「Telegram 账号」中登录');
  accountsEnabled.value = false;
  await nextTick();
  expect(text()).not.toContain('在「Telegram 账号」中登录');
  expect(text()).toContain('请联系管理员登录 Telegram 账号');
});

it.each([false, true])(
  '交易池节点配置指引同时要求已认证和节点管理权限，认证状态为 %s',
  async (authenticated) => {
    session.value.authenticated = authenticated;
    session.value.can_manage_network_options = true;
    await mountPage();
    const text = () => document.querySelector('.freeze-settings')?.textContent;
    await vi.waitFor(() => expect(text()).toContain('允许访问的主机'));
    expect(text()?.includes('请在运行设置中配置交易池节点')).toBe(
      authenticated,
    );
    session.value.can_manage_network_options = false;
    await nextTick();
    expect(text()).not.toContain('请在运行设置中配置交易池节点');
    expect(text()).toContain('请联系管理员配置交易池节点');
  },
);

it('停用 TRON 模块时关闭预警设置，阻止已打开的草稿提交', async () => {
  await mountPage();
  await vi.waitFor(() => expect(button('保存预警来源')).toBeDefined());
  toggle();
  await nextTick();
  const save = button('保存预警来源');
  assert(save);
  expect(save.disabled).toBe(false);
  tronEnabled.value = false;
  save.click();
  await nextTick();
  expect(document.body.textContent).not.toContain('冻结预警设置');
  expect(api.request).toHaveBeenCalledTimes(1);
});

it('部署未就绪可保存来源开关和账号，提交期间不允许重复保存或变更群播', async () => {
  let resolve!: (value: unknown) => void;
  api.request.mockResolvedValueOnce({ data: sources }).mockImplementationOnce(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  await mountPage();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('交易池节点'),
  );
  expect(document.body.textContent).toContain('允许访问的主机');
  expect(document.body.textContent).not.toContain('ENABLE_');
  expect(
    document.querySelector('a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
  expect(document.body.textContent).toContain('机器人令牌可用');
  expect(api.request).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ url: path }),
  );
  toggle();
  await choose(title, '@test');
  expect(document.body.textContent).toContain('请先保存或取消来源修改');
  await click('保存预警来源');
  button('保存预警来源')?.click();
  expect(api.request).toHaveBeenCalledTimes(2);
  expect(api.request).toHaveBeenLastCalledWith(
    expect.objectContaining({
      url: path,
      method: 'PATCH',
      data: {
        version: sources.version,
        pending_enabled: true,
        sentinel_account: 4,
      },
    }),
  );
  resolve({ data: enabled });
  await vi.waitFor(() =>
    expect(document.body.textContent).not.toContain('请先保存或取消来源修改'),
  );
  expect(button('保存预警来源')?.disabled).toBe(true);
});

it('账号不可用时须重新选择或关闭，版本冲突保留草稿并锁定写入直到重载', async () => {
  api.request
    .mockResolvedValueOnce({ data: { ...enabled, accounts: [] } })
    .mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: {} },
    })
    .mockResolvedValueOnce({ data: enabled });
  await mountPage();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('当前账号已不可用'),
  );
  await choose(title, '关闭群消息采集');
  await click('保存预警来源');
  expect(api.request).toHaveBeenLastCalledWith(
    expect.objectContaining({
      data: {
        version: enabled.version,
        pending_enabled: true,
        sentinel_account: null,
      },
    }),
  );
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('请重新加载后再操作'),
  );
  expect(button('保存预警来源')?.disabled).toBe(true);
  await click('重新加载');
  await vi.waitFor(() =>
    expect(document.querySelector('.account-select')?.textContent).toContain(
      '@test',
    ),
  );
});

it('按启用地址搜索，确认准确的群身份与余额公开范围后才提交，可移除绑定', async () => {
  const row = { ...group, id: 12, address, address_id: 5, group_id: group.id };
  api.get.mockImplementation(
    async (url: string, cfg: { params: { enabled?: boolean } }) => {
      const results =
        url === '/tron/addresses/' && cfg.params.enabled
          ? [
              { id: 5, address, enabled: true },
              { id: 7, address: '已停用', enabled: false },
            ]
          : [];
      return { count: results.length, results };
    },
  );
  api.request
    .mockResolvedValueOnce({ data: sources })
    .mockResolvedValueOnce({
      data: { ...sources, broadcasts: [row], version: enabled.version },
    })
    .mockResolvedValueOnce({ data: sources });
  await mountPage();
  await vi.waitFor(() => expect(button('添加群播')?.disabled).toBe(true));
  await choose('搜索已启用的监控地址', address);
  expect(api.get).toHaveBeenCalledWith('/tron/addresses/', {
    params: expect.objectContaining({ enabled: true, page: 1 }),
  });
  expect(document.body.textContent).not.toContain('已停用');
  await choose(
    '发送机器人和目标群组',
    `测试机器人 → 通知群 (${group.chat_id})`,
  );
  await click('添加群播');
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '私聊备注',
    ),
  );
  const dialog = document.querySelector('.ant-modal')?.textContent;
  for (const value of [group.chat_id, address, '测试机器人', 'USDT', 'TRX'])
    expect(dialog).toContain(value);
  expect(api.request).toHaveBeenCalledTimes(1);
  await click('确认绑定');
  expect(api.request).toHaveBeenLastCalledWith(
    expect.objectContaining({
      url: `${path}broadcasts/`,
      method: 'POST',
      data: {
        address_id: 5,
        address,
        group_id: group.id,
        chat_id: group.chat_id,
        version: sources.version,
      },
    }),
  );
  await click('移除');
  expect(api.request).toHaveBeenCalledTimes(2);
  await click('确认移除');
  expect(api.request).toHaveBeenLastCalledWith(
    expect.objectContaining({ method: 'DELETE', url: `${path}broadcasts/12/` }),
  );
  await vi.waitFor(() => expect(button('移除')).toBeUndefined());
});

it('区分交易池和第三方提醒，保留观测时间，仅链接合法交易和消息编号', async () => {
  const hash = 'ab'.repeat(32);
  const signal = {
    target_address: address,
    observed_at: '2026-12-17T10:05:00',
    expires_at: '2026-12-17T10:10:00',
  };
  const results = [
    {
      id: 1,
      alert_type: 'usdt_freeze_pending',
      current_value: signal,
      tx_id: hash,
    },
    {
      id: 2,
      alert_type: 'usdt_freeze_sentinel',
      current_value: { ...signal, message_id: 13 },
      tx_id: '',
    },
    {
      id: 3,
      alert_type: 'usdt_frozen_sentinel',
      current_value: { ...signal, message_id: -7 },
      tx_id: '',
    },
  ];
  api.get.mockImplementation(async (url: string) =>
    url === '/tron/alerts/' ? { count: 3, results } : { count: 0, results: [] },
  );
  await mountPage('/?tab=alerts&alert_type=usdt_freeze_pending');
  const rows = await vi.waitFor(() => {
    const items = document.querySelectorAll(
      '.ant-tabs-tabpane-active tbody tr[data-row-key]',
    );
    expect(items).toHaveLength(3);
    return items;
  });
  expect(api.request).not.toHaveBeenCalled();
  expect(api.get).toHaveBeenCalledWith('/tron/alerts/', {
    params: expect.objectContaining({ alert_type: 'usdt_freeze_pending' }),
  });
  for (const row of rows) {
    expect(row.textContent).toContain('10:05:00');
    expect(row.textContent).toContain('10:10:00');
    expect(row.textContent).not.toContain('区块高度');
  }
  expect(rows[0]?.querySelector('a')?.href).toBe(
    `https://tronscan.org/#/transaction/${hash}`,
  );
  expect(rows[1]?.querySelector('a')?.href).toBe(
    'https://t.me/TRONSentinel/13',
  );
  expect(rows[2]?.querySelector('a')).toBeNull();
  expect(rows[2]?.textContent).toContain('待链上核实');
});
