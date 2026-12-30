import type { RechargeAddress } from '#/api/commerce-recharges';
import type { TelegramBot } from '#/api/telegram-bots';

import { nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { afterEach, expect, it, vi } from 'vitest';

import { BotApiError } from '#/api/bot-api-error';

import { createPageTestApp } from '../page-test-helpers';
import BotList from './index.vue';

const api = vi.hoisted(() => ({
  cloneTelegramBotApi: vi.fn(),
  createTelegramBotApi: vi.fn(),
  deleteTelegramBotApi: vi.fn(),
  getTelegramBotsApi: vi.fn(),
  updateTelegramBotApi: vi.fn(),
}));
const recharge = vi.hoisted(() => ({
  getRechargeAddressApi: vi.fn(),
  saveRechargeAddressApi: vi.fn(),
}));
const auth = vi.hoisted(() => ({
  can: vi.fn((_key: string) => true),
  moduleEnabled: vi.fn((_key: string) => true),
}));
vi.mock('#/api/request', () => ({ requestClient: {} }));
vi.mock('#/api/telegram-bots', () => api);
vi.mock('#/api/commerce-recharges', () => recharge);
vi.mock('#/store', () => ({ useAuthStore: () => auth }));

const path = '/admin/telegram-bots';
const bot: TelegramBot = {
  id: 3,
  name: '测试机器人',
  button_count: 5,
  clone_count: 0,
  clone_enabled: true,
  cloned_from: null,
  created_at: '',
  credential_configured: true,
  credential_source: 'stored',
  enabled: true,
  inline_buttons_visible: true,
  reply_keyboard_visible: true,
  telegram_id: '9007199254740993',
  token_env_var: null,
  updated_at: '2026-01-13T05:00:00.000000Z',
  username: 'example_bot',
  welcome_enabled: true,
  welcome_message: '欢迎',
};

const fetcher = vi.fn<typeof fetch>();
let unmount: (() => void) | undefined;

async function mountList(results = [bot]) {
  vi.stubGlobal('fetch', fetcher);
  api.getTelegramBotsApi.mockResolvedValue({
    count: results.length,
    next: null,
    previous: null,
    results,
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { component: BotList, path },
      { component: { render: () => null }, path: '/admin/settings' },
      { component: { render: () => null }, path: '/admin/modules' },
    ],
  });
  await router.push(path);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createPageTestApp(BotList).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return { host, router };
}

afterEach(() => {
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

function labels(scope: ParentNode) {
  return [...scope.querySelectorAll('button')].map((item) =>
    item.textContent?.replaceAll(/\s+/gu, ''),
  );
}

function button(label: string, scope: ParentNode = document) {
  const result = [...scope.querySelectorAll('button')].find(
    (item) => item.textContent?.replaceAll(/\s+/gu, '') === label,
  );
  if (!result) throw new Error(`找不到按钮 ${label}`);
  return result;
}

async function openEditor(host: HTMLElement, action = '编辑') {
  const trigger = await vi.waitFor(() => button(action, host));
  trigger.click();
  return vi.waitFor(() => {
    const dialog = button('保存机器人').closest<HTMLElement>('[role="dialog"]');
    if (!dialog) throw new Error('未打开机器人表单');
    return dialog;
  });
}

it('全权限下行内只保留启停、编辑、克隆和删除，按钮数为纯文本', async () => {
  const { host } = await mountList([bot, { ...bot, id: 4, enabled: false }]);
  await vi.waitFor(() => {
    const rows = [...host.querySelectorAll('tbody tr[data-row-key]')];
    expect(rows).toHaveLength(2);
    for (const [index, row] of rows.entries()) {
      expect(labels(row)).toEqual([
        index === 0 ? '停止' : '启动',
        '编辑',
        '克隆',
        '删除',
      ]);
      const count = [...row.querySelectorAll('td')].find(
        (cell) => cell.textContent?.trim() === '5',
      );
      expect(count).toBeDefined();
      expect(count?.querySelector('button, a, [role="button"]')).toBeNull();
    }
  });
  expect(fetcher).not.toHaveBeenCalled();
  expect(recharge.getRechargeAddressApi).not.toHaveBeenCalled();
});

it('编辑时按需打开客服和充值设置，独立保存收款并保留机器人草稿', async () => {
  const address: RechargeAddress = {
    bot: bot.id,
    telegram_bot_id: String(bot.telegram_id),
    address: `T${'a'.repeat(33)}`,
    enabled: true,
  };
  recharge.getRechargeAddressApi.mockResolvedValue(address);
  recharge.saveRechargeAddressApi.mockResolvedValue({
    ...address,
    enabled: false,
  });
  fetcher
    .mockResolvedValueOnce(
      Response.json({
        authenticated: false,
        local_access: true,
        csrf_token: 'local',
      }),
    )
    .mockResolvedValueOnce(
      Response.json({
        admin_chat_ids: ['42'],
        telegram_bot_id: bot.telegram_id,
      }),
    );
  const { host, router } = await mountList();
  const editor = await openEditor(host);
  expect(labels(editor)).toEqual(
    expect.arrayContaining(['客服设置', '充值设置']),
  );
  expect(fetcher).not.toHaveBeenCalled();
  expect(recharge.getRechargeAddressApi).not.toHaveBeenCalled();
  const draft = editor.querySelector<HTMLInputElement>(
    'input[placeholder="例如：主服务机器人"]',
  );
  if (!draft) throw new Error('找不到机器人名称');
  draft.value = '未保存的名称';
  draft.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();

  button('客服设置', editor).click();
  const support = await vi.waitFor(() => {
    const dialog =
      button('保存客服设置').closest<HTMLElement>('[role="dialog"]');
    if (!dialog) throw new Error('未打开客服设置');
    expect(dialog).not.toBe(editor);
    expect(
      dialog.querySelector<HTMLTextAreaElement>(
        'textarea:not([aria-hidden="true"])',
      )?.value,
    ).toBe('42');
    return dialog;
  });
  expect(fetcher.mock.calls.map(([url]) => url)).toEqual([
    '/api/private-support/session/',
    '/api/private-support/bots/3/settings/',
  ]);
  expect(recharge.getRechargeAddressApi).not.toHaveBeenCalled();
  const close = support.querySelector<HTMLButtonElement>('.ant-modal-close');
  if (!close) throw new Error('找不到客服设置关闭按钮');
  close.click();
  await nextTick();
  expect(draft.value).toBe('未保存的名称');

  button('充值设置', editor).click();
  const payment = await vi.waitFor(() => {
    const input = document.querySelector<HTMLInputElement>(
      'input[aria-label="TRON 主网收款地址"]',
    );
    expect(input?.value).toBe(address.address);
    const dialog = input?.closest<HTMLElement>('[role="dialog"]');
    if (!dialog) throw new Error('未打开收款设置');
    expect(dialog).not.toBe(editor);
    return dialog;
  });
  expect(recharge.getRechargeAddressApi).toHaveBeenCalledExactlyOnceWith(
    bot.id,
    expect.any(AbortSignal),
  );
  expect(payment.textContent).toContain(String(bot.telegram_id));
  const enabled = payment.querySelector<HTMLButtonElement>(
    'button[aria-label="启用收款"]',
  );
  if (!enabled) throw new Error('找不到收款开关');
  enabled.click();
  await nextTick();
  button('核对设置', payment).click();
  await nextTick();
  expect(recharge.saveRechargeAddressApi).not.toHaveBeenCalled();
  button('确认保存', payment).click();
  await vi.waitFor(() =>
    expect(recharge.saveRechargeAddressApi).toHaveBeenCalledExactlyOnceWith(
      address,
      { address: address.address, enabled: false },
    ),
  );
  expect(router.currentRoute.value.fullPath).toBe(path);
  expect(api.updateTelegramBotApi).not.toHaveBeenCalled();
  expect(draft.value).toBe('未保存的名称');
  api.updateTelegramBotApi.mockResolvedValueOnce({
    ...bot,
    name: '未保存的名称',
    updated_at: '2026-01-13T05:01:00Z',
  });
  button('保存机器人', editor).click();
  await vi.waitFor(() =>
    expect(api.updateTelegramBotApi).toHaveBeenCalledExactlyOnceWith(bot.id, {
      expected_updated_at: bot.updated_at,
      name: '未保存的名称',
    }),
  );
});

it('新增机器人时没有客服和充值设置入口', async () => {
  const { host } = await mountList([]);
  const editor = await openEditor(host, '新增机器人');
  expect(labels(editor)).not.toContain('客服设置');
  expect(labels(editor)).not.toContain('充值设置');
  expect(editor.querySelector('[aria-label="启动配置"]')).toBeNull();
  expect(fetcher).not.toHaveBeenCalled();
  expect(recharge.getRechargeAddressApi).not.toHaveBeenCalled();
});

it.each([
  ['can', 'support.manage', '充值设置', '客服设置'],
  ['can', 'commerce.orders', '客服设置', '充值设置'],
  ['moduleEnabled', 'support', '充值设置', '客服设置'],
  ['moduleEnabled', 'recharge', '客服设置', '充值设置'],
] as const)(
  '关闭 %s 下的 %s 后只保留 %s',
  async (check, key, visible, hidden) => {
    auth[check].mockImplementation((item) => item !== key);
    const { host } = await mountList();
    const editor = await openEditor(host);
    expect(labels(editor)).toContain(visible);
    expect(labels(editor)).not.toContain(hidden);
    expect(fetcher).not.toHaveBeenCalled();
    expect(recharge.getRechargeAddressApi).not.toHaveBeenCalled();
  },
);

it('未绑定 Telegram 身份时禁用充值设置且不读取收款地址', async () => {
  const { host } = await mountList([{ ...bot, telegram_id: null }]);
  const editor = await openEditor(host);
  const action = button('充值设置', editor);
  expect(action.disabled).toBe(true);
  action.click();
  await nextTick();
  expect(recharge.getRechargeAddressApi).not.toHaveBeenCalled();
  expect(
    document.querySelector('input[aria-label="TRON 主网收款地址"]'),
  ).toBeNull();
});

it('业务关闭时保留机器人管理和按钮计数，隐藏欢迎、克隆、客服和充值', async () => {
  auth.moduleEnabled.mockImplementation(
    (key) =>
      !['buttons', 'clone', 'recharge', 'support', 'welcome'].includes(key),
  );
  const { host } = await mountList();
  const editor = await openEditor(host);
  const row = host.querySelector('tbody');
  if (!row) throw new Error('找不到机器人列表');
  expect(row.textContent).toContain('测试机器人');
  expect(host.querySelector('thead')?.textContent).toContain('按钮数');
  expect(host.querySelector('thead')?.textContent).not.toContain('欢迎消息');
  expect(host.querySelector('thead')?.textContent).not.toContain('克隆权限');
  expect(editor.textContent).not.toContain('发送欢迎消息');
  expect(editor.textContent).not.toContain('允许克隆');
  expect(labels(row)).toEqual(['停止', '编辑', '删除']);
  expect(labels(editor)).not.toContain('客服设置');
  expect(labels(editor)).not.toContain('充值设置');
});

it('首次加载失败时显示页内错误，通过刷新恢复列表', async () => {
  api.getTelegramBotsApi.mockRejectedValueOnce(
    new BotApiError(503, '服务暂时不可用。'),
  );
  const { host } = await mountList([]);
  await vi.waitFor(() => {
    const alert = host.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain('加载机器人列表失败');
    expect(alert?.textContent).toContain('服务暂时不可用。');
    expect(host.querySelector('table')).toBeNull();
  });
  expect(api.getTelegramBotsApi).toHaveBeenLastCalledWith(
    expect.objectContaining({ page: 1 }),
    expect.objectContaining({ pageHandlesError: true }),
  );
  button('刷新', host).click();
  await vi.waitFor(() => {
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector('table')).not.toBeNull();
  });
});

it('按单机显示轮询证据与阻断，缺少字段及异常回执均不冒报运行', async () => {
  const { host } = await mountList([
    {
      ...bot,
      runtime_state: 'running',
      runtime_checked_at: new Date().toISOString(),
      runtime_blocking_reason: null,
    },
    {
      ...bot,
      id: 4,
      runtime_state: 'blocked',
      runtime_blocking_reason: 'network_disabled',
    },
    {
      ...bot,
      id: 5,
      runtime_state: 'blocked',
      runtime_blocking_reason: 'module_disabled',
    },
    { ...bot, id: 6 },
    {
      ...bot,
      id: 7,
      runtime_state: 'running',
      runtime_blocking_reason: 'synthetic-private-message',
    },
    {
      ...bot,
      id: 8,
      runtime_state: 'stopping',
      runtime_blocking_reason: 'stopping',
      enabled: false,
    },
    {
      ...bot,
      id: 9,
      runtime_state: 'error',
      runtime_blocking_reason: 'credential_rejected',
    },
    {
      ...bot,
      id: 10,
      runtime_state: 'unknown',
      runtime_blocking_reason: 'heartbeat_stale',
    },
  ]);
  const rows = await vi.waitFor(() => {
    const result = [...host.querySelectorAll('tbody tr[data-row-key]')];
    expect(result).toHaveLength(8);
    return result;
  });
  expect(rows[0]?.textContent).toContain('配置启动');
  expect(rows[0]?.textContent).toContain('轮询中');
  expect(rows[0]?.textContent).toContain('身份校验与首次拉取已通过');
  expect(rows[0]?.textContent).toContain('最近心跳');
  expect(rows[1]?.textContent).toContain('配置启动');
  expect(rows[1]?.textContent).toContain('无法确认原因，请刷新');
  expect(rows[1]?.querySelector('a')).toBeNull();
  expect(rows[2]?.textContent).toContain('轮询与投递模块已关闭');
  expect(rows[2]?.querySelector('a')?.getAttribute('href')).toBe(
    '/admin/modules',
  );
  expect(host.querySelector('.bot-runtime-note')?.textContent).toContain(
    '请在模块管理开启机器人轮询与投递',
  );
  expect(rows[3]?.textContent).toContain('状态未知');
  expect(rows[4]?.textContent).toContain('状态未知');
  expect(host.textContent).not.toContain('synthetic-private-message');
  expect(rows[5]?.textContent).toContain('配置停止');
  expect(rows[5]?.textContent).toContain('停止中');
  expect(rows[6]?.textContent).toContain('拒绝了令牌');
  expect(rows[7]?.textContent).toContain('心跳已过期');
  expect(
    rows.filter((row) => row.textContent?.includes('轮询中')),
  ).toHaveLength(1);
});

it('无管理权限时给出阻断处理路径，不暴露设置链接或令牌表单', async () => {
  auth.can.mockImplementation((key) =>
    ['bots.operate', 'bots.read'].includes(key),
  );
  const { host } = await mountList([
    {
      ...bot,
      runtime_state: 'blocked',
      runtime_blocking_reason: 'module_disabled',
    },
  ]);
  const editor = await openEditor(host);
  expect(host.querySelector('tbody')?.textContent).toContain('请联系管理员');
  expect(host.querySelector('tbody a')).toBeNull();
  const note = host.querySelector('.bot-runtime-note')?.textContent;
  expect(note).toContain('请联系管理员');
  expect(note).not.toContain('请在模块管理');
  expect(note).not.toContain('并核对令牌');
  expect(editor.querySelector('input[type="password"]')).toBeNull();
});

it('刷新失败后保留列表，旧单机状态失效，刷新成功再显示轮询中', async () => {
  const { host } = await mountList([
    {
      ...bot,
      runtime_state: 'running',
      runtime_checked_at: new Date().toISOString(),
    },
    { ...bot, id: 4, enabled: false },
  ]);
  const text = () =>
    host.querySelector('tbody tr[data-row-key="3"]')?.textContent;
  await vi.waitFor(() => expect(text()).toContain('轮询中'));
  api.getTelegramBotsApi.mockRejectedValueOnce(new Error('unavailable'));
  button('刷新', host).click();
  await vi.waitFor(() => expect(text()).toContain('状态未知'));
  expect(text()).not.toContain('轮询中');
  expect(text()).toContain('测试机器人');
  expect(button('启动', host).disabled).toBe(true);
  expect(button('停止', host).disabled).toBe(false);
  expect(host.querySelector('[role="alert"]')?.textContent).toContain(
    '仍可停止',
  );
  button('刷新', host).click();
  await vi.waitFor(() => expect(text()).toContain('轮询中'));
  expect(button('启动', host).disabled).toBe(false);
});

it('录入替换令牌时显示停止配置并锁定开关，清空草稿后恢复', async () => {
  const { host } = await mountList();
  const editor = await openEditor(host);
  const token = editor.querySelector<HTMLInputElement>(
    'input[type="password"]',
  );
  const start = editor.querySelector<HTMLButtonElement>(
    'button[aria-label="启动配置"]',
  );
  if (!token || !start) throw new Error('未找到令牌或启停配置');
  const setToken = async (value: string) => {
    token.value = value;
    token.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();
  };
  expect(token.value).toBe('');
  expect(start.getAttribute('aria-checked')).toBe('true');
  await setToken('synthetic-replacement');
  expect(start.disabled).toBe(true);
  expect(start.getAttribute('aria-checked')).toBe('false');
  expect(editor.textContent).toContain('单独启动');
  await setToken('');
  expect(start.disabled).toBe(false);
  expect(start.getAttribute('aria-checked')).toBe('true');
  await setToken('synthetic-replacement');
  api.updateTelegramBotApi.mockRejectedValueOnce(
    new BotApiError(409, 'conflict'),
  );
  button('保存机器人', editor).click();
  await vi.waitFor(() =>
    expect(button('保存机器人', editor).disabled).toBe(true),
  );
  expect(token.value).toBe('');
  expect(token.disabled).toBe(true);
  expect(api.updateTelegramBotApi).toHaveBeenCalledExactlyOnceWith(bot.id, {
    enabled: false,
    expected_updated_at: bot.updated_at,
    token: 'synthetic-replacement',
  });
  expect(editor.textContent).toContain('刷新列表核对');
});
