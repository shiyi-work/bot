import type { CommerceOrder } from '#/api/commerce-orders';

import { createApp, defineComponent, h, nextTick, shallowRef } from 'vue';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { button, choose, click } from './commerce-test-helpers';
import Orders from './orders.vue';

const request = vi.hoisted(() => vi.fn());
const capabilities = shallowRef<string[]>([]);
const user = shallowRef<null | { id: string }>(null);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (code: string) => capabilities.value.includes(code),
    get session() {
      return { user: user.value };
    },
  }),
}));

// 关闭测试中的弹窗动画，避免组件卸载后仍有过渡回调访问已清理的文档。
vi.mock('ant-design-vue', async (importOriginal) => {
  const ant = await importOriginal<typeof import('ant-design-vue')>();
  return {
    ...ant,
    Modal: defineComponent({
      inheritAttrs: false,
      setup(_, { attrs, slots }) {
        return () =>
          h(
            ant.Modal,
            { ...attrs, maskTransitionName: '', transitionName: '' },
            slots,
          );
      },
    }),
  };
});

const order: CommerceOrder = {
  bot: 42,
  bot_name: '商品测试',
  created_at: '2026-12-13T10:30:00+08:00',
  currency: 'USDT',
  delivered_at: null,
  product_name: '订阅商品',
  public_id: '11111111-2222-4333-8444-555555555555',
  quantity: 2,
  status: 'paid',
  telegram_bot_id: '9007199254740993',
  telegram_user_id: '9007199254740995',
  total: '9007199254.740994',
  unit_price: '4503599627.370497',
};
const delivered: CommerceOrder = {
  ...order,
  delivered_at: '2026-12-13T11:30:00+08:00',
  status: 'delivered',
};
const detailUrl = `/commerce/orders/${order.public_id}/`;
let unmount: () => void;

function page(item: CommerceOrder) {
  return { data: { count: 1, next: null, previous: null, results: [item] } };
}

function mountPage() {
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(Orders);
  app.mount(host);
  unmount = () => app.unmount();
}

beforeEach(() => {
  capabilities.value = ['commerce.orders', 'commerce.recharges'];
  user.value = { id: '6' };
});

afterEach(() => {
  vi.useRealTimers();
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it('开通核实中可筛选，转人工后刷新冻结状态，不显示已付或重复交付', async () => {
  const pending: CommerceOrder = {
    ...order,
    service: 12,
    subscription_days: 1,
    subscription_starts_at: null,
    subscription_expires_at: null,
    hold_status: 'pending',
    hold_amount: order.total,
    status: 'pending',
    ledger: null,
  };
  const manual: CommerceOrder = { ...pending, hold_status: 'manual' };
  const filtered = {
    ...page(pending).data,
    summary: {
      amounts: { TRX: '0', USDT: '0' },
      status_counts: { pending: 1 },
    },
  };
  request
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({ data: filtered })
    .mockResolvedValueOnce({ data: pending })
    .mockResolvedValueOnce({ data: manual })
    .mockResolvedValueOnce(page(manual));
  mountPage();
  await choose('订单状态', '开通核实中');
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain(
      '自动核实中',
    ),
  );
  expect(request.mock.lastCall?.[0].params.status).toBe('pending');
  const totals = document.querySelector(
    '[aria-label="筛选结果汇总"]',
  )?.textContent;
  expect(totals).toMatch(/开通核实中\s*1/);
  expect(totals).toMatch(/未开通\s*0/);
  expect(totals).not.toContain(order.total);
  await click('详情');
  const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
  await vi.waitFor(() => expect(dialog()).toContain('当前冻结金额'));
  expect(dialog()).toContain(`${order.total} USDT`);
  expect(dialog()).toContain('待确认开通时间');
  expect(dialog()).not.toMatch(/实付|已交付|未找到匹配的流水|Invalid Date/);
  expect(button('标记交付')).toBeUndefined();
  await click('刷新订单');
  await vi.waitFor(() => expect(dialog()).toContain('待人工核实'));
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain(
      '待人工核实',
    ),
  );
  expect(button('标记交付')).toBeUndefined();
  expect(
    request.mock.calls.every(([cfg]) => !cfg.method || cfg.method === 'GET'),
  ).toBe(true);
});

it('未开通的订单仅显示原冻结金额，解冻不等同于扣款或交付', async () => {
  const failed: CommerceOrder = {
    ...order,
    status: 'failed',
    hold_status: 'released',
    hold_amount: order.total,
    service: 14,
    subscription_days: 1,
    ledger: null,
  };
  request
    .mockResolvedValueOnce(page(failed))
    .mockResolvedValueOnce({ data: failed });
  mountPage();
  await click('详情');
  const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
  await vi.waitFor(() => expect(dialog()).toContain('已解冻'));
  expect(dialog()).toContain('原冻结金额');
  expect(dialog()).toContain('未开通');
  expect(dialog()).not.toMatch(/实付|已交付|当前冻结金额|未找到匹配的流水/);
  expect(button('标记交付')).toBeUndefined();
});

it('已交付提醒套餐展示本次订阅额度和有效期，已结算外部订单展示原冻结金额及扣款流水', async () => {
  const reminder: CommerceOrder = {
    ...delivered,
    service: 11,
    reminder_limit: 5,
    subscription_days: 1,
    subscription_starts_at: '2026-12-13T11:30:00+08:00',
    subscription_expires_at: '2026-12-15T11:30:00+08:00',
  };
  const settled: CommerceOrder = {
    ...reminder,
    public_id: '22222222-2222-4333-8444-555555555555',
    service: 13,
    reminder_limit: 0,
    hold_amount: order.total,
    hold_status: 'settled',
    ledger: {
      amount: `-${order.total}`,
      currency: order.currency,
      created_at: order.created_at,
    },
  };
  request
    .mockResolvedValueOnce(page(reminder))
    .mockResolvedValueOnce({ data: reminder })
    .mockResolvedValueOnce(page(settled))
    .mockResolvedValueOnce({ data: settled });
  mountPage();
  await click('详情');
  const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
  await vi.waitFor(() => expect(dialog()).toContain('最多启用 5 条提醒'));
  expect(dialog()).toContain('2026-12-15 11:30:00');
  await click('关闭');
  await choose('订单状态', '已交付');
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain('已结算'),
  );
  await click('详情');
  await vi.waitFor(() => expect(dialog()).toContain('原冻结金额'));
  expect(dialog()).toContain('实付金额');
  expect(dialog()).toContain(`-${order.total} USDT`);
  expect(dialog()).not.toContain('条提醒');
});

it('商城列表在保存后更新人工进度，交易状态仍为待交付', async () => {
  capabilities.value = ['commerce.orders.read', 'commerce.orders.handle'];
  const initial = {
    ...order,
    handling_status: 'handled',
    handling_version: 1,
  } as const;
  const saved = {
    bot: order.bot,
    public_id: order.public_id,
    handling_status: 'processing',
    handling_version: 2,
  } as const;
  request
    .mockResolvedValueOnce(page(initial))
    .mockResolvedValueOnce({ data: initial })
    .mockResolvedValueOnce({ data: saved })
    .mockResolvedValueOnce(page({ ...order, ...saved }));
  mountPage();
  const rows = () => document.querySelector('tbody')?.textContent;
  await vi.waitFor(() => expect(rows()).toContain('已处理'));
  expect(rows()).toContain('待交付');
  expect(document.querySelector('thead')?.textContent).toContain('人工处理');
  expect(document.body.textContent).toContain('交付状态仅供查看');
  expect(document.body.textContent).not.toContain('只读模式');
  await click('详情');
  await click('编辑状态');
  const option = [...document.querySelectorAll('[aria-label="人工处理"] label')]
    .find((label) => label.textContent?.trim() === '处理中')!
    .querySelector('input')!;
  option.click();
  await nextTick();
  expect(request).toHaveBeenCalledTimes(2);
  expect(rows()).toContain('已处理');
  await click('保存');
  await vi.waitFor(() => expect(rows()).toContain('处理中'));
  expect(rows()).toContain('待交付');
  expect(request.mock.lastCall?.[0].url).toBe('/commerce/orders/');
  expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
    '处理中',
  );
  expect(button('编辑状态')?.disabled).toBe(false);
  expect(button('标记交付')).toBeUndefined();
});

it('本地只读会话能按机器人查单、核对金额和刷新详情', async () => {
  user.value = null;
  capabilities.value = ['commerce.orders.read', 'commerce.recharges'];
  request.mockImplementation(({ url }) => {
    if (url === '/commerce/recharge-bots/') {
      return {
        data: {
          count: 1,
          next: null,
          results: [{ id: order.bot, name: order.bot_name }],
        },
      };
    }
    return url === detailUrl ? { data: order } : page(order);
  });
  mountPage();
  expect(document.body.textContent).toContain('只读');
  await choose('筛选机器人', '商品测试 · #42');
  expect(request.mock.lastCall?.[0].params).toMatchObject({ bot: order.bot });
  await click('详情');
  expect(document.querySelector('tbody')?.textContent).not.toContain('未处理');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(order.unit_price),
  );
  expect(button('标记交付')).toBeUndefined();
  await click('刷新订单');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(order.unit_price),
  );
  expect(button('标记交付')).toBeUndefined();
  expect(
    request.mock.calls.filter(([item]) => item.method === 'POST'),
  ).toHaveLength(0);
});

it('没有查单权限时不请求，撤权时清除列表并丢弃迟到的详情', async () => {
  capabilities.value = ['commerce.recharges', 'commerce.review'];
  let finish!: (response: { data: CommerceOrder }) => void;
  request.mockResolvedValueOnce(page(order)).mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  mountPage();
  await nextTick();
  expect(request).not.toHaveBeenCalled();
  expect(document.body.textContent).toContain('无权查看商城订单');
  capabilities.value = ['commerce.orders.read', 'commerce.recharges'];
  await click('详情');
  expect(request.mock.lastCall?.[0].url).toBe(detailUrl);
  capabilities.value = ['commerce.recharges'];
  await nextTick();
  expect(request.mock.lastCall?.[0].signal.aborted).toBe(true);
  finish({ data: delivered });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(document.body.textContent).not.toContain(order.public_id);
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it('确认期间撤回交付权限时，旧确认按钮无法提交，恢复权限后需重新确认', async () => {
  request
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({ data: order });
  mountPage();
  await click('详情');
  await click('标记交付');
  const confirm = button('确认已交付')!;
  capabilities.value = ['commerce.orders.read', 'commerce.recharges'];
  confirm.click();
  await nextTick();
  expect(request).toHaveBeenCalledTimes(2);
  expect(button('确认已交付')).toBeUndefined();
  expect(button('标记交付')).toBeUndefined();
  expect(document.body.textContent).toContain(order.unit_price);
  capabilities.value = ['commerce.orders', 'commerce.recharges'];
  await nextTick();
  expect(button('确认已交付')).toBeUndefined();
  expect(button('标记交付')).toBeDefined();
});

it('切换账号清除详情和筛选，迟到的列表响应不会覆盖新会话', async () => {
  let finish!: (response: ReturnType<typeof page>) => void;
  request
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({ data: order })
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce({ data: { count: 0, next: null, results: [] } });
  mountPage();
  await click('详情');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(order.unit_price),
  );
  await choose('订单状态', '待交付');
  user.value = { id: '7' };
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('暂无订单'),
  );
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  expect(request.mock.lastCall?.[0].params).toEqual({ page: 1, page_size: 50 });
  finish(page(order));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(document.body.textContent).not.toContain(order.public_id);
});

it('按北京时间和币种跨页查单，丢弃旧汇总，重置后清除全部筛选', async () => {
  vi.setSystemTime(new Date('2026-12-13T16:01:00Z'));
  const summary = {
    amounts: { TRX: '0', USDT: '9007199254740993.000001' },
    status_counts: { delivered: 45, paid: 6 },
  };
  const data = {
    ...page({ ...order, created_at: '2026-12-13T16:01:00Z' }).data,
    count: 51,
    summary,
  };
  let finish!: (result: { data: typeof data }) => void;
  request
    .mockResolvedValueOnce({ data })
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce({ data })
    .mockResolvedValueOnce({ data })
    .mockResolvedValueOnce(page(delivered));
  mountPage();
  const totals = () =>
    document.querySelector('[aria-label="筛选结果汇总"]')?.textContent;
  await vi.waitFor(() => expect(totals()).toContain('51 笔'));
  expect(document.querySelector('tbody')?.textContent).toContain('2026-12-14');
  await choose('订单币种', 'USDT');
  await click('今天');
  await vi.waitFor(() => expect(totals()).toContain(summary.amounts.USDT));
  expect(totals()).toMatch(/待交付\s*6/);
  expect(totals()).toMatch(/已交付\s*45/);
  finish({
    data: {
      ...data,
      summary: { ...summary, amounts: { TRX: '9', USDT: '7' } },
    },
  });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(totals()).toContain(summary.amounts.USDT);
  document.querySelector<HTMLElement>('.ant-pagination-item-2')!.click();
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].params).toEqual({
      currency: 'USDT',
      created_from: '2026-12-14',
      created_to: '2026-12-14',
      page: 2,
      page_size: 50,
    }),
  );
  expect(totals()).toContain(summary.amounts.USDT);
  await click('重置');
  expect(request.mock.lastCall?.[0].params).toEqual({ page: 1, page_size: 50 });
  await vi.waitFor(() => expect(totals()).toBeUndefined());
  for (const input of document.querySelectorAll<HTMLInputElement>(
    '.ant-picker input',
  )) {
    expect(input.value).toBe('');
  }
});

it('按起止日期单独查询，允许同日，禁止选择早于起日的截止日期', async () => {
  vi.setSystemTime(new Date('2026-12-14T02:00:00Z'));
  const data = {
    ...page(order).data,
    summary: {
      amounts: { TRX: '0', USDT: order.total },
      status_counts: { paid: 1 },
    },
  };
  request.mockResolvedValue({ data });
  mountPage();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(order.public_id),
  );
  const start = document.querySelector('input[placeholder="开始日期"]')!;
  start.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  // 两个日期弹层会同时挂载，后打开的截止日期在文档末尾。
  const pick = (date: string) =>
    [
      ...document.querySelectorAll<HTMLElement>(
        `.ant-picker-dropdown td[title="${date}"]`,
      ),
    ].at(-1);
  await vi.waitFor(() => expect(pick('2026-12-11')).toBeTruthy());
  pick('2026-12-11')!.click();
  await nextTick();
  expect(request.mock.lastCall?.[0].params).toEqual({
    created_from: '2026-12-11',
    page: 1,
    page_size: 50,
  });
  const end = document.querySelector('input[placeholder="结束日期"]')!;
  end.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  await vi.waitFor(() =>
    expect(
      pick('2026-12-10')?.classList.contains('ant-picker-cell-disabled'),
    ).toBe(true),
  );
  pick('2026-12-11')!.click();
  await nextTick();
  expect(request.mock.lastCall?.[0].params).toMatchObject({
    created_from: '2026-12-11',
    created_to: '2026-12-11',
  });
  start
    .closest('.ant-picker')!
    .querySelector('.ant-picker-clear')!
    .dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
  await nextTick();
  expect(request.mock.lastCall?.[0].params).toEqual({
    created_to: '2026-12-11',
    page: 1,
    page_size: 50,
  });
});

it('商品码订单展示商品价值和兑换渠道，交付后仍不提示缺少扣款流水', async () => {
  const item: CommerceOrder = {
    ...order,
    payment_channel: 'cdk',
    quantity: 1,
    unit_price: order.total,
  };
  const finished = {
    ...item,
    delivered_at: delivered.delivered_at,
    status: 'delivered',
  } as const;
  request
    .mockResolvedValueOnce({
      data: {
        ...page(item).data,
        summary: {
          amounts: { TRX: '0', USDT: item.total },
          status_counts: { paid: 1 },
        },
      },
    })
    .mockResolvedValueOnce({ data: { ...item, ledger: null } })
    .mockResolvedValueOnce({ data: { ...finished, ledger: null } })
    .mockResolvedValueOnce(page(finished));
  mountPage();
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain(
      '商品码兑换',
    ),
  );
  expect(document.querySelector('tbody')?.textContent).toContain('未扣余额');
  const summary = document.querySelector('[aria-label="筛选结果汇总"]');
  expect(summary?.textContent).toContain('订单金额（含商品码）');
  expect(summary?.textContent).toContain(item.total);
  expect(document.body.textContent).not.toContain('实付');
  await click('详情');
  const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
  await vi.waitFor(() => expect(dialog()).toContain('商品价值'));
  expect(dialog()).toContain('商品码兑换');
  expect(dialog()).toContain('未扣余额');
  expect(dialog()).toContain(`${item.total} USDT`);
  expect(dialog()).not.toContain('实付');
  expect(dialog()).not.toContain('未找到匹配的流水');
  await click('标记交付');
  await click('确认已交付');
  await vi.waitFor(() => expect(dialog()).toContain('交付时间'));
  expect(dialog()).toContain('未扣余额');
  expect(dialog()).not.toContain('未找到匹配的流水');
});

it('订单详情表格显示完整订单、商品和扣款信息，流水缺失与旧接口区分', async () => {
  capabilities.value = ['commerce.orders.read'];
  const ledger = {
    amount: '-9007199254.740994',
    created_at: '2026-12-13T02:30:01Z',
    currency: 'USDT',
  };
  const item = {
    ...delivered,
    handling_status: 'processing',
    handling_version: 1,
  } as const;
  request
    .mockResolvedValueOnce(page(item))
    .mockResolvedValueOnce({
      data: { ...item, payment_channel: 'balance', ledger },
    })
    .mockResolvedValueOnce({ data: { ...item, ledger: null } })
    .mockResolvedValueOnce({ data: item });
  mountPage();
  await click('详情');
  const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
  await vi.waitFor(() => expect(dialog()).toContain(ledger.amount));
  const fields = document.querySelectorAll(
    '[role="dialog"] table[aria-label="订单信息"] th[scope="row"] + td',
  );
  const details = Object.fromEntries(
    [...fields].map((cell) => [
      cell.previousElementSibling?.textContent?.trim(),
      cell.textContent?.trim(),
    ]),
  );
  expect(details).toMatchObject({
    交易状态: '已交付',
    支付方式: '余额支付',
    人工处理: '处理中',
    订单号: order.public_id,
    机器人: `${order.bot_name} · #${order.bot}`,
    'Telegram 机器人 ID': order.telegram_bot_id,
    '用户 ID': order.telegram_user_id,
    下单时间: '2026-12-13 10:30:00 +08:00',
    交付时间: '2026-12-13 11:30:00 +08:00',
  });
  expect(button('编辑状态')).toBeUndefined();
  expect(
    document.querySelector('[role="dialog"] input[type="radio"]'),
  ).toBeNull();
  const purchase = document.querySelector(
    '[role="dialog"] table[aria-label="商品明细"]',
  )!;
  const cells = (selector: string) =>
    [...purchase.querySelectorAll(selector)].map((cell) =>
      cell.textContent?.trim(),
    );
  expect(cells('thead th[scope="col"]')).toEqual([
    '商品',
    '单价',
    '数量',
    '实付金额',
  ]);
  expect(cells('tbody td')).toEqual([
    order.product_name,
    `${order.unit_price} USDT`,
    String(order.quantity),
    `${order.total} USDT`,
  ]);
  expect(cells('tfoot th')).toEqual(['余额流水']);
  expect(cells('tfoot td')[0]).toContain(`${ledger.amount} USDT`);
  expect(cells('tfoot td')[0]).toContain('2026-12-13 10:30:01 +08:00');
  await click('刷新订单');
  await vi.waitFor(() => expect(dialog()).toContain('未找到匹配的流水'));
  await click('刷新订单');
  await vi.waitFor(() => expect(dialog()).toContain('实付金额'));
  expect(dialog()).toContain('余额支付');
  expect(dialog()).not.toContain('余额流水');
  expect(dialog()).not.toContain('未找到匹配的流水');
});

it('按机器人、状态和搜索词查询，旧请求不能覆盖已重置的列表', async () => {
  let finish!: (response: ReturnType<typeof page>) => void;
  request
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({
      data: {
        count: 1,
        next: null,
        results: [{ id: 42, name: order.bot_name }],
      },
    })
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce(page(order))
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce(page(delivered));
  mountPage();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(order.telegram_user_id),
  );
  expect(document.body.textContent).toContain(order.total);
  await choose('筛选机器人', '商品测试 · #42');
  await choose('订单状态', '待交付');
  const input = document.querySelector<HTMLInputElement>(
    'input[aria-label="搜索订单"]',
  )!;
  input.value = `  ${order.public_id}  `;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
  await click('搜索');
  expect(request.mock.lastCall?.[0]).toMatchObject({
    params: {
      bot: 42,
      page: 1,
      page_size: 50,
      search: order.public_id,
      status: 'paid',
    },
    url: '/commerce/orders/',
  });
  await click('重置');
  expect(request.mock.lastCall?.[0].params).toEqual({ page: 1, page_size: 50 });
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain('已交付'),
  );
  finish(page(order));
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(document.querySelector('tbody')?.textContent).toContain('已交付');
});

it('详情核对后再确认，双击只提交当前订单一次并刷新列表', async () => {
  let finish!: (response: { data: CommerceOrder }) => void;
  request
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({ data: order })
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce(page(delivered));
  mountPage();
  await click('详情');
  await click('标记交付');
  expect(request.mock.lastCall?.[0].url).toBe(detailUrl);
  expect(document.body.textContent).toContain(order.unit_price);
  expect(document.body.textContent).toContain(
    `已向用户 ${order.telegram_user_id}`,
  );
  await click('取消');
  await click('标记交付');
  const confirm = button('确认已交付')!;
  confirm.click();
  confirm.click();
  await nextTick();
  expect(request).toHaveBeenCalledTimes(3);
  expect(request.mock.lastCall?.[0]).toMatchObject({
    data: { bot: order.bot },
    method: 'POST',
    url: `${detailUrl}deliver/`,
  });
  finish({ data: delivered });
  await vi.waitFor(() => {
    expect(document.querySelector('tbody')?.textContent).toContain('已交付');
    expect(document.querySelector('[role="dialog"]')?.textContent).toContain(
      '交付时间',
    );
  });
  expect(button('标记交付')).toBeUndefined();
});

it('交付响应超时后先刷新状态，已交付记录没有再次提交的入口', async () => {
  request
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({ data: order })
    .mockRejectedValueOnce(new Error('模拟网络中断'))
    .mockResolvedValueOnce({ data: delivered })
    .mockResolvedValueOnce(page(delivered));
  mountPage();
  await click('详情');
  await click('标记交付');
  await click('确认已交付');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('未能确认交付结果'),
  );
  expect(button('标记交付')).toBeUndefined();
  await click('刷新订单');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('交付时间'),
  );
  expect(button('标记交付')).toBeUndefined();
  expect(
    request.mock.calls.filter(([item]) => item.method === 'POST'),
  ).toHaveLength(1);
});

it('列表加载失败可以重试，详情归属不一致时不能提交', async () => {
  request
    .mockRejectedValueOnce(new Error('模拟请求失败'))
    .mockResolvedValueOnce(page(order))
    .mockResolvedValueOnce({ data: { ...order, bot: 123 } });
  mountPage();
  await click('重试');
  await click('详情');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('订单或机器人与所选记录不一致'),
  );
  expect(button('标记交付')).toBeUndefined();
  expect(request).toHaveBeenCalledTimes(3);
});

it('关闭详情后丢弃旧回包，再次打开时以最新交付状态为准', async () => {
  let finish!: (response: { data: CommerceOrder }) => void;
  request
    .mockResolvedValueOnce(page(order))
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce({ data: delivered })
    .mockResolvedValueOnce(page(delivered));
  mountPage();
  await click('详情');
  await click('关闭');
  expect(request.mock.calls[1]?.[0].signal.aborted).toBe(true);
  await click('详情');
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain('已交付'),
  );
  finish({ data: order });
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(button('标记交付')).toBeUndefined();
  expect(document.body.textContent).toContain('交付时间');
  expect(request).toHaveBeenCalledTimes(4);
});
