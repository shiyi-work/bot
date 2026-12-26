import type { BalanceAdjustment } from '#/api/commerce-balances';
import type { TelegramUser } from '#/api/telegram-directory';

import { createApp, h, nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { afterEach, assert, beforeEach, expect, it, vi } from 'vitest';

import { button, click, input } from './commerce-test-helpers';
import Users from './users.vue';

const request = vi.hoisted(() => vi.fn());
const operator = shallowRef('7');
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) =>
      ['directory.read', 'bots.read', 'commerce.orders'].includes(key),
    moduleEnabled: () => true,
    get session() {
      return { authenticated: true, user: { id: operator.value } };
    },
  }),
}));

const path = '/admin/commerce/users';
const adjustments = '/commerce/balance-adjustments/';
const user = {
  balance_version: 'balance-v1',
  bot: 101,
  bot_name: '测试商城',
  first_name: '小林',
  first_seen_at: null,
  id: 17,
  is_active: true,
  is_bot: false,
  language_code: 'zh',
  last_name: '',
  last_seen_at: null,
  message_count: 3,
  telegram_bot_id: '9007199254740993',
  telegram_id: '9007199254740995',
  trx_balance: '1.000001',
  usdt_balance: '9007199254.740993',
  username: 'test_user',
} satisfies TelegramUser;
const entry = {
  amount: '-1.000001',
  balance_after: '0',
  balance_before: user.trx_balance,
  bot: user.bot,
  created_at: '2026-12-21T08:00:00Z',
  currency: 'TRX',
  operator: 'test_operator',
  public_id: '11111111-2222-4333-8444-555555555555',
  reason: '核对测试订单',
  telegram_bot_id: user.telegram_bot_id,
  telegram_user_id: user.telegram_id,
  user: user.id,
} satisfies BalanceAdjustment;

function page<T>(results: T[], count = results.length) {
  return { data: { count, next: null, previous: null, results } };
}

let unmount: () => void;

async function mount(rows: TelegramUser[] = [user]) {
  request.mockImplementation(({ url, params }) => {
    if (url === '/bots/101/') return { data: { id: 101, name: user.bot_name } };
    if (url === '/bots/202/') return { data: { id: 202, name: '另一商城' } };
    if (url === '/users/') return page(params.bot === 101 ? rows : []);
    throw new Error(`未预期的请求 ${url}`);
  });
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ component: Users, name: 'CommerceUsers', path }],
  });
  await router.push(`${path}?bot=101`);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp({ render: () => h(RouterView) }).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  await vi.waitFor(() => expect(button('编辑余额')).toBeTruthy());
  return router;
}

const writes = () =>
  request.mock.calls.filter(([item]) => item.method === 'POST');

async function preview() {
  await click('编辑余额');
  await input('目标余额', '0');
  await input('调整原因', entry.reason);
  await click('核对调整');
}

beforeEach(() => {
  operator.value = '7';
});

afterEach(() => {
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it('停用用户、Bot 和缺少余额版本的旧数据不能调账', async () => {
  await mount([
    { ...user, is_active: false },
    { ...user, id: 18, telegram_id: 18, is_bot: true },
    { ...user, id: 19, telegram_id: 19, balance_version: null },
    { ...user, id: 20, telegram_id: 20 },
  ]);
  const editors = [...document.querySelectorAll('tbody button')].filter(
    (node) => node.textContent?.trim() === '编辑余额',
  );
  expect(editors.map((node) => node.hasAttribute('disabled'))).toEqual([
    true,
    true,
    true,
    false,
  ]);
});

it('分币种显示账面、冻结和可用余额，目标余额不能低于冻结金额，允许精确调整到冻结额', async () => {
  const wallet = {
    ...user,
    trx_frozen: '0.500001',
    trx_available: '0.5',
    usdt_frozen: '9007199254.740992',
    usdt_available: '0.000001',
  };
  await mount([wallet]);
  const rows = document.querySelector('tbody')?.textContent;
  expect(rows).toContain('账面 1.000001');
  expect(rows).toContain('冻结 0.500001');
  expect(rows).toContain('可用 0.5');
  expect(rows).toContain('冻结 9007199254.740992');
  expect(rows).toContain('可用 0.000001');
  await click('编辑余额');
  await input('调整原因', entry.reason);
  await input('目标余额', '0.5');
  expect(button('核对调整')?.disabled).toBe(true);
  expect(document.body.textContent).toContain('目标账面余额不能低于冻结金额');
  const usdt = document.querySelector<HTMLInputElement>(
    'input[type="radio"][value="USDT"]',
  );
  assert(usdt);
  usdt.click();
  await nextTick();
  await input('目标余额', '9007199254.740991');
  expect(button('核对调整')?.disabled).toBe(true);
  await input('目标余额', wallet.usdt_frozen);
  await click('核对调整');
  const dialog = document.querySelector('[role="dialog"]')?.textContent;
  expect(dialog).toContain('调整后可用0 USDT');
  expect(dialog).toContain('-0.000001 USDT');
  expect(writes()).toHaveLength(0);
  request.mockResolvedValueOnce({
    data: {
      ...entry,
      amount: '-0.000001',
      currency: 'USDT',
      balance_before: wallet.usdt_balance,
      balance_after: wallet.usdt_frozen,
    },
  });
  await click('确认调账');
  expect(writes()[0]?.[0].data).toMatchObject({
    currency: 'USDT',
    expected_balance: wallet.usdt_balance,
    target_balance: wallet.usdt_frozen,
  });
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].url).toBe('/users/'),
  );
});

it('冻结金额与可用余额不匹配时拒绝核对，避免展示错误的调整结果', async () => {
  await mount([{ ...user, trx_frozen: '0.5', trx_available: '0.5' }]);
  await click('编辑余额');
  await input('调整原因', entry.reason);
  await input('目标余额', '1');
  expect(button('核对调整')?.disabled).toBe(true);
  expect(document.body.textContent).toContain('余额信息不完整或不一致');
  expect(writes()).toHaveLength(0);
});

it('切换币种后精确保留六位小数，核对后双击只提交一次并刷新列表', async () => {
  await mount();
  await click('编辑余额');
  const usdt = document.querySelector<HTMLInputElement>(
    'input[type="radio"][value="USDT"]',
  );
  assert(usdt);
  usdt.click();
  await nextTick();
  await input('目标余额', '9007199254.740994');
  await input('调整原因', ` ${entry.reason} `);
  await click('核对调整');
  expect(writes()).toHaveLength(0);
  const dialog = document.querySelector('[role="dialog"]')?.textContent;
  expect(dialog).toContain(user.telegram_id);
  expect(dialog).toContain(user.usdt_balance);
  expect(dialog).toContain('9007199254.740994');
  expect(dialog).toContain('0.000001');
  expect(dialog).toContain(entry.reason);

  const pending = Promise.withResolvers<{ data: object }>();
  request.mockReturnValueOnce(pending.promise);
  const save = button('确认调账');
  assert(save);
  save.click();
  save.click();
  await nextTick();
  expect(writes()).toHaveLength(1);
  expect(writes()[0]?.[0].url).toBe(adjustments);
  expect(writes()[0]?.[0].data).toEqual({
    balance_version: user.balance_version,
    bot: user.bot,
    currency: 'USDT',
    expected_balance: user.usdt_balance,
    reason: entry.reason,
    request_id: expect.stringMatching(/^[\da-f-]{36}$/iu),
    target_balance: '9007199254.740994',
    telegram_bot_id: user.telegram_bot_id,
    telegram_user_id: user.telegram_id,
    user: user.id,
  });
  const balance = '9007199254.740994';
  request.mockResolvedValueOnce(
    page([{ ...user, balance_version: 'balance-v2', usdt_balance: balance }]),
  );
  pending.resolve({
    data: {
      ...entry,
      amount: '0.000001',
      balance_after: balance,
      balance_before: user.usdt_balance,
      currency: 'USDT',
    },
  });
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain(balance),
  );
  expect(writes()).toHaveLength(1);
});

it('拒绝负数、超出精度或范围、原值以及空白原因', async () => {
  await mount();
  await click('编辑余额');
  await input('调整原因', entry.reason);
  for (const amount of [
    '-1',
    '0.0000001',
    '9223372036854.775808',
    '1.000001',
  ]) {
    await input('目标余额', amount);
    expect(button('核对调整')?.disabled).toBe(true);
  }
  await input('目标余额', '0');
  await input('调整原因', '   ');
  expect(button('核对调整')?.disabled).toBe(true);
  expect(writes()).toHaveLength(0);
});

it('调账超时仅重试原 UUID 和原目标，重放成功后刷新余额', async () => {
  await mount();
  await preview();
  request.mockRejectedValueOnce(new Error('timeout'));
  await click('确认调账');
  await vi.waitFor(() => expect(button('重试原请求')?.disabled).toBe(false));
  expect(writes()).toHaveLength(1);
  const original = { ...writes()[0]?.[0].data };
  expect(original).toMatchObject({
    currency: 'TRX',
    expected_balance: user.trx_balance,
    request_id: expect.any(String),
    target_balance: '0',
  });
  request.mockResolvedValueOnce({ data: entry });
  await click('重试原请求');
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].url).toBe('/users/'),
  );
  expect(writes()).toHaveLength(2);
  expect(writes()[1]?.[0].data).toEqual(original);
});

it('余额冲突后只允许刷新列表，不能重放过期调整', async () => {
  await mount();
  await preview();
  request.mockRejectedValueOnce({
    isAxiosError: true,
    response: { data: {}, status: 409 },
  });
  await click('确认调账');
  await vi.waitFor(() => expect(button('刷新列表')?.disabled).toBe(false));
  expect(document.body.textContent).toContain('余额或账户信息已变化');
  expect(button('重试原请求')).toBeUndefined();
  await click('刷新列表');
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].url).toBe('/users/'),
  );
  expect(writes()).toHaveLength(1);
});

it.each(['机器人', '操作员'])('切换%s后废弃旧的调账确认', async (kind) => {
  const router = await mount();
  await preview();
  const save = button('确认调账');
  assert(save);
  if (kind === '机器人') await router.replace(`${path}?bot=202`);
  else operator.value = '8';
  await vi.waitFor(() => expect(button('确认调账')).toBeUndefined());
  save.click();
  await nextTick();
  expect(writes()).toHaveLength(0);
});

it('调账记录按机器人和用户分页，遇到其他用户的记录拒绝展示', async () => {
  await mount();
  request.mockResolvedValueOnce(page([entry], 45));
  await click('调账记录');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(entry.reason),
  );
  const query = {
    bot: user.bot,
    page: 1,
    telegram_bot_id: user.telegram_bot_id,
    user: user.id,
  };
  expect(request.mock.lastCall?.[0]).toMatchObject({
    params: query,
    url: adjustments,
  });
  expect(document.body.textContent).toContain(entry.operator);
  expect(document.body.textContent).toContain(entry.public_id);
  expect(document.body.textContent).toContain(entry.amount);
  const next = document.querySelector<HTMLElement>('.ant-pagination-item-2');
  assert(next);
  request.mockResolvedValueOnce(
    page([{ ...entry, reason: '不应显示的调账', user: user.id + 1 }], 45),
  );
  next.click();
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].params).toMatchObject({
      ...query,
      page: 2,
    }),
  );
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('无法加载调账记录'),
  );
  expect(document.body.textContent).not.toContain('不应显示的调账');
  expect(writes()).toHaveLength(0);
});
