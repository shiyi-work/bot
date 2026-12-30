import type {
  CommerceRecharge,
  RechargeAddress,
  RechargeBot,
} from '#/api/commerce-recharges';

import { nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { afterEach, assert, beforeEach, expect, it, vi } from 'vitest';

import { createPageTestApp } from '../page-test-helpers';
import {
  button,
  choose,
  click,
  input,
  pendingRequest,
} from './commerce-test-helpers';
import Recharges from './recharges.vue';

const request = vi.hoisted(() => vi.fn());
const can = vi.hoisted(() => vi.fn());
const network = vi.hoisted(() =>
  vi.fn().mockResolvedValue({ recharge_ready: true }),
);
vi.mock('#/api/runtime-status', () => ({ getRuntimeStatusApi: network }));
const userId = shallowRef<string>();
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can,
    moduleEnabled: () => true,
    get session() {
      return { user: userId.value ? { id: userId.value } : null };
    },
  }),
}));

const path = '/admin/commerce/recharges';
let unmount: (() => void) | undefined;

function page<T>(results: T[]) {
  return {
    data: { count: results.length, next: null, previous: null, results },
  };
}

async function mountPage(query = '') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { component: { template: '<div />' }, path: '/admin/settings' },
      {
        component: Recharges,
        name: 'CommerceRechargeReview',
        path,
      },
    ],
  });
  await router.push(path + query);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createPageTestApp(RouterView).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return router;
}

afterEach(() => {
  vi.useRealTimers();
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  userId.value = undefined;
  request.mockReset();
  can.mockReset();
});

const bot = {
  id: 101,
  name: '机器人测试',
  telegram_bot_id: '9007199254740993',
} satisfies RechargeBot;
const secondBot = {
  ...bot,
  id: 102,
  telegram_bot_id: '9007199254740994',
} satisfies RechargeBot;
const address: RechargeAddress = {
  bot: bot.id,
  telegram_bot_id: bot.telegram_bot_id,
  address: `T${'a'.repeat(33)}`,
  enabled: true,
};
const pending: CommerceRecharge = {
  amount: null,
  block_number: null,
  block_timestamp: null,
  bot: bot.id,
  bot_name: bot.name,
  created_at: '2026-12-14T01:00:00+08:00',
  credited_at: null,
  currency: 'USDT',
  display_status: '待到账',
  event_index: null,
  expected_amount: '9007199254.740994',
  expires_at: '2026-12-14T01:30:00+08:00',
  is_automatic: true,
  notification: null,
  order_number: 'RC0123456789ABCDEF0123',
  receiving_address: address.address,
  requested_amount: '9007199254.74',
  reviewed_at: null,
  status: 'pending',
  telegram_bot_id: bot.telegram_bot_id,
  telegram_user_id: '9007199254740995',
  tx_id: null,
};
const credited = {
  ...pending,
  amount: pending.expected_amount,
  block_number: '88899901',
  block_timestamp: '2026-12-14T01:29:59+08:00',
  credited_at: '2026-12-14T01:31:15+08:00',
  display_status: '已入账',
  event_index: 0,
  status: 'credited',
  tx_id: 'a'.repeat(64),
  notification: {
    attempts: 1,
    balance: '9007199260.740994',
    last_error: 'Telegram 限流',
    next_attempt_at: '2026-12-14T01:34:15+08:00',
    sent_at: null,
    status: 'pending',
  },
} satisfies CommerceRecharge;
const botsPath = '/commerce/recharge-bots/';
const ordersPath = '/commerce/recharges/';
const detailPath = `${ordersPath}${pending.order_number}/`;
const addressPath = `${botsPath}${bot.id}/address/`;
const body = () => document.body.textContent;
const table = () => document.querySelector('tbody')?.textContent;

beforeEach(() => {
  can.mockImplementation((code: string) => code === 'commerce.recharges');
});

it('充值列表分列显示人工进度和入账状态，保留到账通知状态', async () => {
  request.mockResolvedValueOnce(
    page([{ ...credited, handling_status: 'processing', handling_version: 1 }]),
  );
  await mountPage();
  await vi.waitFor(() => expect(table()).toContain('处理中'));
  expect(document.querySelector('thead')?.textContent).toContain('人工处理');
  expect(table()).toContain('已入账');
  expect(table()).toContain('等待重试');
});

it('无权查看时只提示权限不足，不加载数据或提供登录表单', async () => {
  can.mockReturnValue(false);
  await mountPage('?bot=101');
  expect(body()).toContain('无权查看充值记录');
  expect(document.querySelector('input[name="username"]')).toBeNull();
  expect(document.querySelector('input[type="password"]')).toBeNull();
  expect(document.querySelector('a[href^="/admin/login/"]')).toBeNull();
  expect(request).not.toHaveBeenCalled();
});

it('按机器人精确恢复，筛选使用完整字符串，重置后丢弃迟到的回包', async () => {
  let finish!: (value: ReturnType<typeof page<CommerceRecharge>>) => void;
  request
    .mockResolvedValueOnce(page([bot]))
    .mockResolvedValueOnce(page([pending]))
    .mockResolvedValueOnce(page([pending]))
    .mockResolvedValueOnce(page([pending]))
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce(page([credited]));
  await mountPage('?bot=101');
  await vi.waitFor(() => expect(table()).toContain(pending.telegram_user_id));
  expect(request.mock.calls[0]?.[0]).toMatchObject({
    url: botsPath,
    params: { id: 101 },
  });
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    url: ordersPath,
    params: { bot: 101 },
  });
  expect(table()).toContain(pending.expected_amount);
  expect(table()).not.toContain('未处理');
  expect(button('收款设置')).toBeUndefined();
  await choose('充值币种', 'USDT');
  await choose('订单状态', '待处理');
  await input('搜索充值订单', `  ${pending.telegram_user_id}  `);
  await click('搜索');
  expect(request.mock.lastCall?.[0]).toMatchObject({
    url: ordersPath,
    params: {
      bot: 101,
      page: 1,
      page_size: 50,
      currency: 'USDT',
      status: 'pending',
      search: pending.telegram_user_id,
    },
  });
  await click('重置');
  expect(request.mock.lastCall?.[0].params).toEqual({
    bot: 101,
    page: 1,
    page_size: 50,
  });
  await vi.waitFor(() => expect(table()).toContain('已入账'));
  finish(page([pending]));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(table()).toContain('等待重试');
});

it('默认查询全部机器人，按列表记录的归属打开详情并保留完整 ID', async () => {
  const other = {
    ...pending,
    bot: secondBot.id,
    order_number: 'RCBOT2',
    telegram_bot_id: secondBot.telegram_bot_id,
  };
  request
    .mockResolvedValueOnce(page([other, pending]))
    .mockResolvedValueOnce({ data: other });
  await mountPage();
  await vi.waitFor(() => expect(table()).toContain(other.order_number));
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.calls[0]?.[0]).toMatchObject({ url: ordersPath });
  expect(request.mock.calls[0]?.[0].params).toEqual({ page: 1, page_size: 50 });
  expect(table()).toContain('机器人测试 · #101');
  expect(table()).toContain('机器人测试 · #102');
  expect(table()).toContain(other.telegram_bot_id);
  expect(body()).toContain('只读');
  expect(button('收款设置')).toBeUndefined();
  await click('详情');
  await vi.waitFor(() =>
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
      other.order_number,
    ),
  );
  expect(request.mock.lastCall?.[0]).toMatchObject({
    url: `${ordersPath}RCBOT2/`,
    params: { bot: 102 },
  });
});

it('全部机器人列表切换账号时关闭详情，重新读取新账号的订单', async () => {
  userId.value = '17';
  request
    .mockResolvedValueOnce(page([pending]))
    .mockResolvedValueOnce({ data: pending })
    .mockResolvedValueOnce(page([]));
  await mountPage();
  await click('详情');
  await vi.waitFor(() => expect(body()).toContain(pending.receiving_address));
  userId.value = '18';
  await vi.waitFor(() => expect(body()).toContain('暂无充值订单'));
  expect(body()).not.toContain(pending.receiving_address);
  expect(body()).not.toContain(pending.order_number);
  expect(request.mock.calls[1]?.[0].signal.aborted).toBe(true);
  expect(request).toHaveBeenCalledTimes(3);
});

it('指定的机器人加载失败时，仅在重试成功后按同一编号查单', async () => {
  request
    .mockRejectedValueOnce(new Error('模拟超时'))
    .mockResolvedValueOnce(page([bot]))
    .mockResolvedValueOnce(page([pending]));
  await mountPage('?bot=101');
  await vi.waitFor(() => expect(body()).toContain('机器人加载失败'));
  expect(request).toHaveBeenCalledTimes(1);
  expect(document.querySelector('table')).toBeNull();
  await click('重试');
  await vi.waitFor(() => expect(table()).toContain(pending.order_number));
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    url: botsPath,
    params: { id: 101 },
  });
  expect(request.mock.calls[2]?.[0]).toMatchObject({
    url: ordersPath,
    params: { bot: 101 },
  });
});

it('从全部机器人选定收款目标并清除选择，地址和订单随之切换', async () => {
  can.mockReturnValue(true);
  request.mockImplementation(({ url, params }) => {
    if (url === botsPath) return page([bot]);
    if (url === ordersPath) return page(params.bot ? [pending] : []);
    if (url === addressPath) return { data: address };
    throw new Error('未知请求');
  });
  const router = await mountPage('?source=test');
  await vi.waitFor(() => expect(body()).toContain('暂无充值订单'));
  expect(button('收款设置')).toBeUndefined();
  expect(request).toHaveBeenCalledTimes(1);
  await choose('全部机器人', '机器人测试 · #101');
  await vi.waitFor(() => expect(body()).toContain(address.address));
  expect(router.currentRoute.value.query).toEqual({
    source: 'test',
    bot: '101',
  });
  expect(table()).toContain(pending.order_number);
  expect(button('收款设置')).toBeDefined();
  const clear = document.querySelector('.ant-select-clear');
  assert.isNotNull(clear);
  clear.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  await vi.waitFor(() =>
    expect(router.currentRoute.value.query).toEqual({ source: 'test' }),
  );
  await vi.waitFor(() => expect(body()).toContain('暂无充值订单'));
  expect(body()).not.toContain(address.address);
  expect(button('收款设置')).toBeUndefined();
  expect(request.mock.lastCall?.[0].params).toEqual({ page: 1, page_size: 50 });
});

it('切换到全部机器人后丢弃迟到的指定机器人查询', async () => {
  let finish!: (response: ReturnType<typeof page<RechargeBot>>) => void;
  request
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValue(page([pending]));
  const router = await mountPage('?bot=102');
  expect(document.querySelector('table')).toBeNull();
  await router.replace(path);
  await vi.waitFor(() => expect(table()).toContain(pending.order_number));
  finish(page([secondBot]));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(request).toHaveBeenCalledTimes(2);
  expect(table()).toContain(pending.order_number);
});

it('指定的机器人不存在、ID 无效或返回其他机器人的订单时不回退到全部', async () => {
  request
    .mockResolvedValueOnce(page([]))
    .mockResolvedValueOnce(page([bot]))
    .mockResolvedValueOnce(page([{ ...pending, bot: secondBot.id }]))
    .mockResolvedValueOnce(page([]));
  const router = await mountPage('?bot=102');
  await vi.waitFor(() => expect(body()).toContain('机器人不存在'));
  for (const raw of ['?bot=abc', '?bot=', '?bot', '?bot=101&bot=102']) {
    await router.replace(path + raw);
    await vi.waitFor(() => expect(body()).toContain('机器人不存在'));
    expect(document.querySelector('table')).toBeNull();
    expect(request).toHaveBeenCalledTimes(1);
  }
  await router.replace(`${path}?bot=101`);
  await vi.waitFor(() => expect(body()).toContain('充值订单加载失败'));
  expect(body()).not.toContain(pending.order_number);
  await click('重试');
  await vi.waitFor(() => expect(body()).toContain('当前机器人暂无充值订单'));
});

it('刷新订单展示实际入账、链上凭证和通知结果，不出现人工入账操作', async () => {
  request
    .mockResolvedValueOnce(page([bot]))
    .mockResolvedValueOnce(page([pending]))
    .mockResolvedValueOnce({ data: credited })
    .mockResolvedValueOnce(page([credited]))
    .mockResolvedValueOnce({
      data: {
        ...credited,
        notification: {
          ...credited.notification,
          last_error: '',
          sent_at: credited.credited_at,
          status: 'sent',
        },
      },
    })
    .mockResolvedValueOnce(page([credited]));
  await mountPage('?bot=101');
  await click('详情');
  await vi.waitFor(() => expect(body()).toContain('Telegram 限流'));
  expect(request.mock.calls[2]?.[0]).toMatchObject({
    url: detailPath,
    params: { bot: 101 },
  });
  expect(table()).toContain('已入账');
  expect(body()).toContain(credited.notification.balance);
  expect(body()).toContain(credited.telegram_bot_id);
  expect(body()).toContain(credited.tx_id);
  expect(body()).toContain(credited.block_number);
  expect(
    document.querySelector('a[target="_blank"]')?.getAttribute('href'),
  ).toBe(`https://tronscan.org/#/transaction/${credited.tx_id}`);
  expect(body()).not.toContain('审核');
  await click('刷新进度');
  await vi.waitFor(() => expect(body()).toContain('已发送'));
  expect(body()).not.toContain('Telegram 限流');
  expect(request.mock.calls.every(([config]) => !config.method)).toBe(true);
});

it('切换同名机器人会关闭旧详情并拒绝串单，旧详情回包不覆盖新机器人', async () => {
  let finish!: (value: { data: CommerceRecharge }) => void;
  const other = {
    ...pending,
    order_number: 'RCBOT2',
    bot: 102,
    telegram_bot_id: secondBot.telegram_bot_id,
  };
  request
    .mockResolvedValueOnce(page([bot]))
    .mockResolvedValueOnce(page([pending]))
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce(page([secondBot]))
    .mockResolvedValueOnce(page([other]))
    .mockResolvedValueOnce({ data: credited });
  const router = await mountPage('?bot=101');
  await click('详情');
  await router.replace(`${path}?bot=102`);
  await vi.waitFor(() => expect(table()).toContain(other.order_number));
  expect(request.mock.calls[2]?.[0].signal.aborted).toBe(true);
  finish({ data: credited });
  await click('详情');
  await vi.waitFor(() => expect(body()).toContain('与所选记录不一致'));
  expect(body()).not.toContain(credited.tx_id);
});

it('登录的员工超管可以配置地址，核对后携带原状态和身份防止并发覆盖', async () => {
  can.mockReturnValue(true);
  const next = `T${'b'.repeat(33)}`;
  let finish!: (value: { data: RechargeAddress }) => void;
  request.mockImplementation(({ url, method }) => {
    if (url === botsPath) return page([bot]);
    if (url === ordersPath) return page([]);
    if (method === 'PUT')
      return new Promise((resolve) => {
        finish = resolve;
      });
    return { data: address };
  });
  await mountPage('?bot=101');
  await click('收款设置');
  expect(body()).toContain('链上充值核验已就绪');
  expect(body()).toContain('仅在扫块与到账核验服务就绪后才接受新的链上充值单');
  await input('TRON 主网收款地址', 'T');
  expect(button('核对设置')?.disabled).toBe(true);
  await input('TRON 主网收款地址', ` ${next} `);
  await click('核对设置');
  expect(body()).toContain(bot.telegram_bot_id);
  expect(body()).toContain('已创建的订单仍使用下单时的收款地址');
  const confirm = button('确认保存');
  assert.isDefined(confirm);
  confirm.click();
  confirm.click();
  await nextTick();
  expect(
    request.mock.calls.filter(([item]) => item.method === 'PUT'),
  ).toHaveLength(1);
  expect(request.mock.lastCall?.[0]).toMatchObject({
    method: 'PUT',
    url: addressPath,
    data: {
      address: next,
      enabled: true,
      previous_address: address.address,
      previous_enabled: true,
      telegram_bot_id: bot.telegram_bot_id,
    },
  });
  finish({ data: { ...address, address: next } });
  await vi.waitFor(() =>
    expect(document.querySelector('[role="dialog"]')).toBeNull(),
  );
  expect(body()).toContain(next);
  expect(body()).not.toContain(address.address);
});

it('链上充值核验未就绪时仍可查历史、管理站内充值码和收款配置', async () => {
  can.mockReturnValue(true);
  network.mockResolvedValueOnce({ recharge_ready: false });
  request.mockImplementation(({ url }) => {
    if (url === botsPath) return page([bot]);
    if (url === ordersPath) return page([pending]);
    if (url === addressPath) return { data: address };
    throw new Error('未知请求');
  });
  await mountPage('?bot=101');
  await vi.waitFor(() => expect(body()).toContain('链上充值核验未就绪'));
  await vi.waitFor(() => expect(table()).toContain(pending.order_number));
  expect(button('收款设置')?.disabled).toBe(false);
  expect(button('充值码管理')?.disabled).toBe(false);
  expect(
    document.querySelector('a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
});

it('停用地址遇到未知响应时先重新读取，不允许重复写入旧配置', async () => {
  can.mockReturnValue(true);
  let enabled = true;
  request.mockImplementation(({ url, method }) => {
    if (url === botsPath) return page([bot]);
    if (url === ordersPath) return page([]);
    if (method === 'PUT') {
      enabled = false;
      throw new Error('模拟超时');
    }
    return { data: { ...address, enabled } };
  });
  await mountPage('?bot=101');
  await click('收款设置');
  const toggle = document.querySelector<HTMLButtonElement>(
    '[aria-label="启用收款"]',
  );
  assert.isNotNull(toggle);
  toggle.click();
  await nextTick();
  await click('核对设置');
  await click('确认保存');
  await vi.waitFor(() => expect(body()).toContain('未能确认保存结果'));
  expect(request.mock.lastCall?.[0].data.enabled).toBe(false);
  expect(button('收款设置')).toBeUndefined();
  await click('重新加载');
  await vi.waitFor(() => expect(body()).toContain('收款已停用'));
  expect(
    request.mock.calls.filter(([item]) => item.method === 'PUT'),
  ).toHaveLength(1);
});

it('仅历史待审核申请显示页内审核入口，过期自动单提示停止付款', async () => {
  can.mockImplementation(
    (code: string) =>
      code === 'commerce.recharges' || code === 'commerce.review',
  );
  const old = {
    ...pending,
    currency: '',
    display_status: '待审核',
    expected_amount: null,
    expires_at: null,
    is_automatic: false,
    requested_amount: null,
    tx_id: 'b'.repeat(64),
  };
  const expired = { ...pending, status: 'expired', display_status: '已过期' };
  request
    .mockResolvedValueOnce(page([bot]))
    .mockResolvedValueOnce(page([old]))
    .mockResolvedValueOnce({ data: old })
    .mockResolvedValueOnce(page([expired]))
    .mockResolvedValueOnce({ data: expired });
  await mountPage('?bot=101');
  await click('详情');
  await vi.waitFor(() => expect(button('审核到账申请')).toBeDefined());
  await click('关闭');
  await click('刷新');
  await vi.waitFor(() => expect(table()).toContain('已过期'));
  await click('详情');
  await vi.waitFor(() => expect(body()).toContain('请勿继续付款'));
  expect(button('审核到账申请')).toBeUndefined();
});

it('按方式、通知和下单日期筛选充值，汇总含所有页且不损失金额精度', async () => {
  vi.setSystemTime(new Date('2026-12-13T17:05:00Z'));
  const data = {
    ...page([credited]).data,
    count: 123,
    summary: {
      amounts: { TRX: '10.000001', USDT: '9007199254740995.123456' },
      status_counts: { credited: 123, expired: 0, pending: 0, rejected: 0 },
    },
  };
  request.mockResolvedValueOnce(page([bot])).mockResolvedValue({ data });
  await mountPage('?bot=101');
  await vi.waitFor(() => expect(table()).toContain(credited.order_number));
  await choose('充值方式', '自动入账');
  await choose('到账通知', '等待重试');
  await click('今天');
  expect(request.mock.lastCall?.[0].params).toEqual({
    bot: 101,
    created_from: '2026-12-14',
    created_to: '2026-12-14',
    mode: 'automatic',
    notification_status: 'retrying',
    page: 1,
    page_size: 50,
  });
  const totals = () =>
    document.querySelector('[aria-label="筛选结果汇总"]')?.textContent;
  await vi.waitFor(() => expect(totals()).toContain('123 笔'));
  expect(totals()).toMatch(/已入账\s*123/);
  expect(totals()).toContain(data.summary.amounts.USDT);
  expect(totals()).toContain(data.summary.amounts.TRX);
  await click('重置');
  expect(request.mock.lastCall?.[0].params).toEqual({
    bot: 101,
    page: 1,
    page_size: 50,
  });
});

it('旧接口不支持新筛选时提示重置，避免展示未筛选记录', async () => {
  request.mockResolvedValueOnce(page([bot])).mockResolvedValue(page([pending]));
  await mountPage('?bot=101');
  await vi.waitFor(() => expect(table()).toContain(pending.order_number));
  await choose('充值方式', '历史申请');
  await vi.waitFor(() => expect(body()).toContain('请重置后查询'));
  expect(body()).not.toContain(pending.order_number);
  await click('重置');
  await vi.waitFor(() => expect(table()).toContain(pending.order_number));
});

it('同名机器人切换时，旧身份的收款配置不得出现在新机器人表单', async () => {
  can.mockReturnValue(true);
  request.mockImplementation(({ url, params }) => {
    if (url === botsPath)
      return page(params.id === 102 ? [secondBot] : [bot, secondBot]);
    if (url === ordersPath) return page([]);
    return { data: address };
  });
  await mountPage('?bot=101');
  await vi.waitFor(() => expect(body()).toContain(address.address));
  await choose('全部机器人', '机器人测试 · #102');
  await vi.waitFor(() => expect(body()).toContain('机器人身份已变化'));
  expect(body()).not.toContain(address.address);
  expect(button('收款设置')).toBeUndefined();
});

it('初次配置保留空地址与原停用状态，字段校验失败后可更正地址', async () => {
  can.mockReturnValue(true);
  request.mockImplementation(({ url, method }) => {
    if (url === botsPath) return page([bot]);
    if (url === ordersPath) return page([]);
    if (method === 'PUT')
      throw Object.assign(new Error('收款地址无效。'), {
        isAxiosError: true,
        response: { status: 400, data: { address: ['收款地址无效。'] } },
      });
    return { data: { ...address, address: '', enabled: false } };
  });
  await mountPage('?bot=101');
  await click('收款设置');
  await input('TRON 主网收款地址', address.address);
  await click('核对设置');
  await click('确认保存');
  await vi.waitFor(() => expect(body()).toContain('收款地址无效。'));
  expect(button('核对设置')).toBeDefined();
  expect(request.mock.lastCall?.[0]).toMatchObject({
    url: addressPath,
    method: 'PUT',
    data: {
      address: address.address,
      enabled: true,
      previous_address: '',
      previous_enabled: false,
      telegram_bot_id: bot.telegram_bot_id,
    },
  });
});

it('充值码入口仅在选定机器人后显示，切换机器人后丢弃旧渠道响应', async () => {
  can.mockReturnValue(true);
  const old = pendingRequest<{ data: object }>();
  request.mockImplementation(({ url, params }) => {
    if (url === botsPath)
      return page(params.id === 102 ? [secondBot] : [bot, secondBot]);
    if (url === addressPath) return { data: address };
    if (url === `${botsPath}102/address/`) {
      return {
        data: {
          ...address,
          bot: 102,
          telegram_bot_id: secondBot.telegram_bot_id,
        },
      };
    }
    if (url === '/commerce/cdk-bots/101/settings/') return old.promise;
    if (url === '/commerce/cdk-bots/102/settings/') {
      return {
        data: {
          bot: 102,
          recharge_enabled: false,
          telegram_bot_id: secondBot.telegram_bot_id,
        },
      };
    }
    return page([]);
  });
  const router = await mountPage();
  expect(button('充值码管理')).toBeUndefined();
  await router.replace(`${path}?bot=101`);
  await click('充值码管理');
  await vi.waitFor(() => expect(body()).toContain('充值码渠道'));
  await router.replace(`${path}?bot=102`);
  await vi.waitFor(() => expect(body()).not.toContain('充值码渠道'));
  await click('充值码管理');
  await vi.waitFor(() =>
    expect(body()).toContain('充值码管理 · 机器人测试 #102'),
  );
  old.resolve({
    data: {
      bot: 101,
      recharge_enabled: true,
      telegram_bot_id: bot.telegram_bot_id,
    },
  });
  await nextTick();
  await nextTick();
  expect(button('生成充值码')).toBeUndefined();
  expect(
    request.mock.calls
      .filter(([request]) => request.url === '/commerce/cdks/')
      .map(([request]) => request.params.bot),
  ).toEqual([101, 102]);
});
