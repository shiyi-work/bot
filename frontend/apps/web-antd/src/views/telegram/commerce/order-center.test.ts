import type { CenterPage } from '#/api/commerce-center';
import type { CommerceOrder } from '#/api/commerce-orders';
import type { CommerceRecharge } from '#/api/commerce-recharges';

import { createApp, nextTick, shallowRef } from 'vue';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { button, choose, click, input } from './commerce-test-helpers';
import OrderCenter from './order-center.vue';

const request = vi.hoisted(() => vi.fn());
const permissions = shallowRef<string[]>([]);
const disabledModules = shallowRef<string[]>([]);
const local = shallowRef(true);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (code: string) => permissions.value.includes(code),
    moduleEnabled: (key: string) => !disabledModules.value.includes(key),
    session: { local_access: local.value, user: null },
  }),
}));

const centerUrl = '/commerce/order-center/';
const shopUrl = '/commerce/orders/';
const rechargeUrl = '/commerce/recharges/';
const common = {
  bot: 17,
  bot_name: '合成商城',
  created_at: '2026-12-15T05:00:00Z',
  currency: 'USDT',
  telegram_bot_id: '9007199254740995',
  telegram_user_id: '9007199254740993',
} as const;
const shop: CommerceOrder = {
  ...common,
  delivered_at: null,
  product_name: '月度会员',
  public_id: 'aaaaaaaa-1111-4111-8111-000000000001',
  quantity: 1,
  status: 'paid',
  total: '9007199254.740993',
  unit_price: '9007199254.740993',
};
const recharge: CommerceRecharge = {
  ...common,
  amount: null,
  block_number: null,
  block_timestamp: null,
  created_at: '2026-12-15T05:15:00Z',
  credited_at: null,
  display_status: '待到账',
  event_index: null,
  expected_amount: '10.000001',
  expires_at: '2026-12-15T05:45:00Z',
  is_automatic: true,
  notification: null,
  order_number: 'RCTEST001',
  receiving_address: 'T' + 'a'.repeat(33),
  requested_amount: '10',
  reviewed_at: null,
  status: 'pending',
  tx_id: null,
};

const shopRow = { ...shop, kind: 'shop' } as const;
const rechargeRow = { ...recharge, kind: 'recharge' } as const;
const legacy: CommerceRecharge = {
  ...recharge,
  display_status: '待审核',
  expected_amount: null,
  expires_at: null,
  is_automatic: false,
  requested_amount: null,
  tx_id: 'b'.repeat(64),
};
const creditedRow = {
  ...rechargeRow,
  amount: '3.100009',
  created_at: '2026-12-15T04:55:00Z',
  credited_at: '2026-12-15T04:57:00Z',
  display_status: '已入账',
  expected_amount: '3.100009',
  order_number: 'RCTEST002',
  requested_amount: '3.1',
  status: 'credited',
} as const;
const summary = {
  recharge: {
    amounts: { TRX: '0', USDT: creditedRow.amount },
    status_counts: { credited: 1, pending: 1 },
  },
  shop: {
    amounts: { TRX: '0', USDT: shop.total },
    status_counts: { paid: 1 },
  },
};
const mixedPage: CenterPage = {
  count: 3,
  next: null,
  previous: null,
  results: [rechargeRow, shopRow, creditedRow],
  summary,
};
const rechargePage: CenterPage = {
  ...mixedPage,
  count: 2,
  results: [rechargeRow, creditedRow],
  summary: { ...summary, shop: null },
};

let unmount: () => void;
function mountPage() {
  const app = createApp(OrderCenter);
  const host = document.createElement('div');
  document.body.append(host);
  app.mount(host);
  unmount = () => app.unmount();
}

const center = 'section[aria-label="全部订单"]';
const panel = () => document.querySelector<HTMLElement>(center);
const rows = () =>
  document.querySelectorAll<HTMLButtonElement>(`${center} button.order-row`);
const centerCalls = () =>
  request.mock.calls.filter(([config]) => config.url === centerUrl);

beforeEach(() => {
  local.value = true;
  disabledModules.value = [];
  permissions.value = ['commerce.orders.read', 'commerce.recharges'];
  request.mockImplementation(({ url }) => {
    if (url === centerUrl) return { data: mixedPage };
    if (url === shopUrl + shop.public_id + '/') return { data: shop };
    if (url === rechargeUrl + recharge.order_number + '/')
      return { data: recharge };
    if (url === '/commerce/recharge-bots/')
      return { data: { count: 1, results: [{ id: 17, name: '合成商城' }] } };
    throw new Error('未预期的订单请求');
  });
});

afterEach(() => {
  vi.useRealTimers();
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it('统一查单只请求一页，卡片按下单时间穿插标注两类订单并分别汇总', async () => {
  request.mockResolvedValueOnce({
    data: {
      ...mixedPage,
      results: [
        { ...rechargeRow, handling_status: 'handled', handling_version: 2 },
        { ...shopRow, handling_status: 'processing', handling_version: 1 },
        { ...creditedRow, handling_status: 'unhandled', handling_version: 0 },
      ],
    },
  });
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  expect(request).toHaveBeenCalledTimes(1);
  expect(request.mock.lastCall?.[0]).toMatchObject({ url: centerUrl });
  expect(request.mock.lastCall?.[0].params).toEqual({ page: 1, page_size: 50 });
  expect(document.querySelectorAll('.ant-card')).toHaveLength(1);
  expect(document.querySelectorAll(center)).toHaveLength(1);
  expect(document.querySelector('[aria-label="订单类型"]')).toBeNull();
  expect(panel()?.querySelector('a[href]')).toBeNull();
  const totals = panel()?.querySelector('header')?.textContent;
  expect(totals).toContain('共 3 笔');
  expect(totals).toMatch(/交易待处理\s*2/);
  expect(totals).toContain('商城订单金额');
  expect(totals).toContain(shop.total);
  expect(totals).toContain('充值入账');
  expect(totals).toContain(creditedRow.amount);
  const [first, second, third] = rows();
  expect(first?.textContent).toContain('充值订单');
  expect(first?.textContent).toContain(recharge.order_number);
  expect(first?.textContent).toContain('待到账');
  expect(first?.textContent).toContain('人工 · 已处理');
  expect(first?.textContent).toContain('应到账 10.000001 USDT');
  expect(second?.textContent).toContain('商城订单');
  expect(second?.textContent).toContain('余额支付');
  expect(second?.textContent).toContain(shop.public_id);
  expect(second?.textContent).toContain(shop.product_name);
  expect(second?.textContent).toContain(shop.telegram_user_id);
  expect(second?.textContent).toContain('待交付');
  expect(second?.textContent).toContain('人工 · 处理中');
  expect(third?.textContent).toContain('充值订单');
  expect(third?.textContent).toContain(creditedRow.order_number);
  expect(third?.textContent).toContain('已入账');
  expect(third?.textContent).toContain('人工 · 未处理');
  expect(
    [...rows()].map((row) => row.querySelector('time')?.textContent),
  ).toEqual([
    '2026-12-15 13:15:00',
    '2026-12-15 13:00:00',
    '2026-12-15 12:55:00',
  ]);
});

it('交易待处理同时统计待交付、开通核实中和待到账，未开通与冻结订单不计销售额', async () => {
  const manual = {
    ...shopRow,
    public_id: 'aaaaaaaa-1111-4111-8111-000000000002',
    status: 'pending',
    hold_status: 'manual',
    hold_amount: '12',
    total: '12',
  };
  const failed = {
    ...shopRow,
    public_id: 'aaaaaaaa-1111-4111-8111-000000000003',
    status: 'failed',
    hold_status: 'released',
    hold_amount: '13',
    total: '13',
  };
  request.mockResolvedValueOnce({
    data: {
      ...mixedPage,
      count: 4,
      results: [manual, failed, shopRow, rechargeRow],
      summary: {
        ...summary,
        shop: {
          ...summary.shop,
          status_counts: { paid: 1, pending: 1, failed: 1 },
        },
      },
    },
  });
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(4));
  const totals = panel()?.querySelector('header')?.textContent;
  expect(totals).toMatch(/交易待处理\s*3/);
  expect(totals).toContain(shop.total);
  expect(totals).not.toMatch(/12 USDT|13 USDT/);
  expect(rows()[0]?.textContent).toContain('余额冻结 · 待人工核实');
  expect(rows()[0]?.textContent).toContain('开通核实中');
  expect(rows()[1]?.textContent).toContain('未开通');
  expect(rows()[1]?.textContent).toContain('已解冻 · 未扣余额');
  expect(rows()[3]?.textContent).toContain('待到账');
  expect(panel()?.textContent).not.toContain('已交付');
});

it('订单中心区分商品码与充值，不把商品价值误标为实付', async () => {
  const redeemed = { ...shop, payment_channel: 'cdk' } as const;
  request
    .mockResolvedValueOnce({
      data: {
        ...mixedPage,
        results: [rechargeRow, { ...redeemed, kind: 'shop' }, creditedRow],
      },
    })
    .mockResolvedValueOnce({ data: { ...redeemed, ledger: null } });
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  expect(panel()?.querySelector('header')?.textContent).toContain(
    '商城订单金额（含商品码）',
  );
  expect(rows()[1]?.textContent).toContain('商品码兑换');
  expect(rows()[1]?.textContent).toContain('未扣余额');
  expect(rows()[1]?.textContent).toContain(redeemed.total);
  expect(rows()[0]?.textContent).not.toContain('支付');
  expect(rows()[2]?.textContent).not.toContain('商品码');
  rows()[1]!.click();
  const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
  await vi.waitFor(() => expect(dialog()).toContain('商品价值'));
  expect(dialog()).not.toContain('实付');
  expect(dialog()).not.toContain('未找到匹配的流水');
});

it('本机只读按所点订单查询对应详情，保留机器人和完整标识', async () => {
  request.mockResolvedValueOnce({
    data: {
      ...mixedPage,
      results: [{ ...legacy, kind: 'recharge' }, shopRow, creditedRow],
    },
  });
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  rows()[1]!.click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('实付金额'),
  );
  expect(request.mock.lastCall?.[0].url).toBe(shopUrl + shop.public_id + '/');
  expect(button('标记交付')).toBeUndefined();
  await click('关闭');
  request.mockResolvedValueOnce({ data: legacy });
  rows()[0]!.click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(legacy.tx_id),
  );
  expect(request.mock.lastCall?.[0]).toMatchObject({
    params: { bot: 17 },
    url: rechargeUrl + recharge.order_number + '/',
  });
  expect(button('审核到账申请')).toBeUndefined();
  expect(
    request.mock.calls.every(([cfg]) => !cfg.method || cfg.method === 'GET'),
  ).toBe(true);
});

it('两类订单按同一页码翻页，保留筛选，重置后回到第一页', async () => {
  vi.setSystemTime(new Date('2026-12-14T16:01:00Z'));
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  await input('统一查单', '  ' + common.telegram_user_id + '  ');
  await click('搜索');
  await choose('全部机器人', '合成商城 · #17');
  await choose('订单币种', 'USDT');
  document.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click();
  await nextTick();
  const filtered = {
    bot: 17,
    currency: 'USDT',
    created_from: '2026-12-15',
    created_to: '2026-12-15',
    page: 1,
    page_size: 50,
    pending: true,
    search: common.telegram_user_id,
  };
  const pendingPage: CenterPage = {
    count: 51,
    next: centerUrl + '?page=2',
    previous: null,
    results: Array.from({ length: 50 }, (_, i) => ({
      ...rechargeRow,
      order_number: 'RC' + i,
    })),
    summary: {
      recharge: {
        amounts: { TRX: '0', USDT: '0' },
        status_counts: { pending: 50 },
      },
      shop: summary.shop,
    },
  };
  request.mockResolvedValueOnce({ data: pendingPage });
  await click('今天');
  await vi.waitFor(() => expect(rows()).toHaveLength(50));
  expect(centerCalls().at(-1)?.[0].params).toEqual(filtered);
  expect(panel()?.querySelectorAll('.ant-pagination')).toHaveLength(1);
  expect(panel()?.textContent).toMatch(/待处理\s*51/);
  expect(panel()?.textContent).toContain(shop.total);
  request.mockResolvedValueOnce({
    data: {
      ...pendingPage,
      previous: centerUrl,
      next: null,
      results: [shopRow],
    },
  });
  panel()!.querySelector<HTMLElement>('.ant-pagination-item-2')!.click();
  await vi.waitFor(() => expect(rows()).toHaveLength(1));
  expect(rows()[0]?.textContent).toContain(shop.public_id);
  expect(centerCalls().at(-1)?.[0].params).toEqual({ ...filtered, page: 2 });
  await click('重置');
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  expect(centerCalls().at(-1)?.[0].params).toEqual({ page: 1, page_size: 50 });
});

it('查询失败后按原条件重试，迟到的旧页面不能覆盖空结果或汇总', async () => {
  let finish!: (value: { data: CenterPage }) => void;
  request.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  mountPage();
  await input('统一查单', '缺货商品');
  request.mockRejectedValueOnce(new Error('offline'));
  await click('搜索');
  await vi.waitFor(() => expect(panel()?.textContent).toContain('加载失败'));
  const empty = { amounts: { TRX: '0', USDT: '0' }, status_counts: {} };
  request.mockResolvedValueOnce({
    data: {
      ...mixedPage,
      count: 0,
      results: [],
      summary: { shop: empty, recharge: empty },
    },
  });
  await click('重试');
  await vi.waitFor(() => expect(panel()?.textContent).toContain('未找到'));
  expect(centerCalls()).toHaveLength(3);
  expect(centerCalls()[2]?.[0].params).toEqual({
    page: 1,
    page_size: 50,
    search: '缺货商品',
  });
  finish({ data: mixedPage });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(rows()).toHaveLength(0);
  expect(panel()?.textContent).toContain('共 0 笔');
  expect(panel()?.textContent).not.toContain(shop.total);
  expect(panel()?.textContent).not.toContain(creditedRow.amount);
});

it('商城审核员只看充值，撤销读取权限后清空列表和已打开的详情', async () => {
  local.value = false;
  permissions.value = ['commerce.review', 'commerce.recharges'];
  request.mockResolvedValueOnce({ data: rechargePage });
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(2));
  expect(panel()?.textContent).toContain('充值入账');
  expect(panel()?.textContent).not.toContain('商城订单金额');
  expect(panel()?.textContent).not.toContain('商城订单');
  rows()[0]!.click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(recharge.receiving_address),
  );
  permissions.value = [];
  await nextTick();
  expect(panel()).toBeNull();
  expect(document.body.textContent).toContain('无权查看订单');
  expect(document.body.textContent).not.toContain(recharge.receiving_address);
  expect(document.body.textContent).not.toContain(recharge.order_number);
  expect(request).toHaveBeenCalledTimes(2);
});

it('停用订单来源后关闭旧详情，保留其他订单与共享的机器人筛选', async () => {
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  rows()[0]!.click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(recharge.receiving_address),
  );
  request.mockResolvedValueOnce({
    data: {
      ...mixedPage,
      count: 1,
      results: [shopRow],
      summary: { ...summary, recharge: null },
    },
  });
  disabledModules.value = ['recharge'];
  await vi.waitFor(() => expect(rows()).toHaveLength(1));
  expect(document.body.textContent).not.toContain(recharge.receiving_address);
  expect(document.body.textContent).toContain('全部机器人');
  expect(panel()?.textContent).toContain(shop.public_id);
  expect(panel()?.textContent).not.toContain('充值入账');

  request.mockResolvedValueOnce({ data: rechargePage });
  disabledModules.value = ['orders'];
  await vi.waitFor(() => expect(rows()).toHaveLength(2));
  expect(panel()?.textContent).not.toContain('商城订单金额');
  expect(panel()?.textContent).toContain('充值入账');

  disabledModules.value = ['orders', 'recharge'];
  await nextTick();
  expect(panel()).toBeNull();
  expect(centerCalls()).toHaveLength(3);
});

it('切换成仅看充值的角色后，包含商城汇总的旧权限响应不能显示', async () => {
  local.value = false;
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(3));
  request.mockResolvedValueOnce({ data: { ...rechargePage, summary } });
  permissions.value = ['commerce.recharges'];
  await vi.waitFor(() =>
    expect(panel()?.textContent).toContain('订单范围已变更'),
  );
  expect(rows()).toHaveLength(0);
  expect(panel()?.textContent).not.toContain(shop.total);
  request.mockResolvedValueOnce({ data: rechargePage });
  await click('重试');
  await vi.waitFor(() => expect(rows()).toHaveLength(2));
  expect(panel()?.textContent).not.toContain('商城订单金额');
});

const missingCenter = { isAxiosError: true, response: { status: 404 } };
const pendingSummary = {
  amounts: { TRX: '0', USDT: '0' },
  status_counts: { pending: 1 },
};

it('本地旧服务缺少统一接口时，按微秒合并两类完整结果，仅请求有权限的列表', async () => {
  const shopPage = {
    count: 1,
    results: [{ ...shop, created_at: '2026-12-15T05:00:00.123001Z' }],
    summary: summary.shop,
  };
  const oldRecharges = {
    count: 1,
    results: [{ ...recharge, created_at: '2026-12-15T05:00:00.123002Z' }],
    summary: pendingSummary,
  };
  request
    .mockRejectedValueOnce(missingCenter)
    .mockResolvedValueOnce({ data: shopPage })
    .mockResolvedValueOnce({ data: oldRecharges });
  mountPage();
  await vi.waitFor(() => expect(rows()).toHaveLength(2));
  expect(rows()[0]?.textContent).toContain(recharge.order_number);
  expect(rows()[1]?.textContent).toContain(shop.public_id);
  expect(panel()?.textContent).not.toContain('人工 ·');
  expect(request.mock.calls.map(([cfg]) => cfg.url)).toEqual([
    centerUrl,
    shopUrl,
    rechargeUrl,
  ]);
  request
    .mockRejectedValueOnce(missingCenter)
    .mockResolvedValueOnce({ data: oldRecharges });
  permissions.value = ['commerce.recharges'];
  await vi.waitFor(() => expect(rows()).toHaveLength(1));
  expect(rows()[0]?.textContent).toContain(recharge.order_number);
  expect(panel()?.textContent).not.toContain('商城订单金额');
  expect(request.mock.calls.slice(3).map(([cfg]) => cfg.url)).toEqual([
    centerUrl,
    rechargeUrl,
  ]);
});

it('本地旧接口只返回一部分订单时提示重启，避免展示错误分页', async () => {
  request
    .mockRejectedValueOnce(missingCenter)
    .mockResolvedValueOnce({
      data: { count: 101, results: [shop], summary: summary.shop },
    })
    .mockResolvedValueOnce({
      data: { count: 1, results: [recharge], summary: pendingSummary },
    });
  mountPage();
  await vi.waitFor(() =>
    expect(panel()?.textContent).toContain('重启本地后端'),
  );
  expect(rows()).toHaveLength(0);
  expect(panel()?.textContent).not.toContain(recharge.order_number);
});

it('正式会话遇到 404 不改查旧列表', async () => {
  local.value = false;
  request.mockRejectedValueOnce(missingCenter);
  mountPage();
  await vi.waitFor(() => expect(panel()?.textContent).toContain('加载失败'));
  expect(request).toHaveBeenCalledTimes(1);
});
