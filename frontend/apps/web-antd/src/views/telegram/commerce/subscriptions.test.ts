import type { ShopSubscription } from '#/api/commerce-subscriptions';

import { createApp, nextTick, shallowRef } from 'vue';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { choose, click, input } from './commerce-test-helpers';
import Subscriptions from './subscriptions.vue';

const request = vi.hoisted(() => vi.fn());
const grants = shallowRef<string[]>([]);
const disabledModules = shallowRef<string[]>([]);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (code: string) => grants.value.includes(code),
    moduleEnabled: (key: string) => !disabledModules.value.includes(key),
    session: { user: { id: '5' } },
  }),
}));

const path = '/commerce/subscriptions/';
const item: ShopSubscription = {
  bot: 4,
  bot_name: '测试商城',
  expires_at: '2027-01-16T10:32:00Z',
  id: 1,
  latest_order: '11111111-2222-4333-8444-555555555555',
  latest_quantity: 2,
  product: 4,
  product_name: '月度套餐',
  starts_at: '2026-10-18T10:32:00Z',
  status: 'active',
  subscription_days: 30,
  telegram_bot_id: '9007199254740993',
  telegram_user_id: '9007199254740995',
};
const page = (record: ShopSubscription = item, count = 1) => ({
  data: { count, results: [record], next: null, previous: null },
});
const body = () => document.body.textContent;
let unmount: () => void;
function mount() {
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(Subscriptions);
  app.mount(host);
  unmount = () => app.unmount();
}
beforeEach(() => {
  disabledModules.value = [];
  grants.value = [
    'commerce.subscriptions.read',
    'commerce.recharges',
    'commerce.orders.read',
  ];
});
afterEach(() => {
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it('按有效期显示最新套餐，查看对应订单的续订时段和份数', async () => {
  request.mockResolvedValueOnce(page()).mockResolvedValueOnce({
    data: {
      bot: item.bot,
      bot_name: item.bot_name,
      telegram_bot_id: item.telegram_bot_id,
      telegram_user_id: item.telegram_user_id,
      public_id: item.latest_order,
      product_name: item.product_name,
      subscription_days: 30,
      subscription_starts_at: '2026-11-17T10:32:00Z',
      subscription_expires_at: item.expires_at,
      quantity: 2,
      created_at: '2026-11-10T05:00:00Z',
      delivered_at: '2026-11-10T05:00:00Z',
      status: 'delivered',
      currency: 'TRX',
      unit_price: '15',
      total: '30',
    },
  });
  mount();
  await vi.waitFor(() => expect(body()).toContain(item.telegram_user_id));
  expect(body()).toContain('生效中');
  expect(body()).toContain('2027-01-16 18:32:00');
  expect(request.mock.calls[0]?.[0]).toMatchObject({
    url: path,
    params: { page: 1, page_size: 50 },
  });
  await click('查看订单');
  await vi.waitFor(() => expect(body()).toContain('合计 60 天'));
  expect(body()).toContain('2026-11-17 18:32:00');
  expect(request.mock.lastCall?.[0].url).toBe(
    '/commerce/orders/' + item.latest_order + '/',
  );
  expect(request).toHaveBeenCalledTimes(2);
});
it('关闭商城订单后保留订阅，重新打开模块时不自动重查旧详情', async () => {
  request
    .mockResolvedValueOnce(page())
    .mockReturnValueOnce(new Promise(() => {}));
  mount();
  await click('查看订单');
  expect(request).toHaveBeenCalledTimes(2);
  disabledModules.value = ['orders'];
  await nextTick();
  expect(body()).toContain(item.product_name);
  expect(body()).not.toContain('查看订单');
  disabledModules.value = [];
  await nextTick();
  expect(body()).toContain('查看订单');
  expect(request).toHaveBeenCalledTimes(2);
});
it('维持状态筛选与翻页，重置后不展示旧结果', async () => {
  request.mockResolvedValue(page({ ...item, status: 'expired' }, 55));
  mount();
  await vi.waitFor(() => expect(body()).toContain(item.product_name));
  await input('搜索订阅', '  月度  ');
  await click('搜索');
  await choose('订阅状态', '已到期');
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].params).toMatchObject({
      status: 'expired',
      search: '月度',
    }),
  );
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-pagination-item-2')).not.toBeNull(),
  );
  document.querySelector<HTMLElement>('.ant-pagination-item-2')!.click();
  await vi.waitFor(() =>
    expect(request.mock.lastCall?.[0].params).toMatchObject({
      status: 'expired',
      page: 2,
      search: '月度',
    }),
  );
  await click('重置');
  expect(request.mock.lastCall?.[0].params).toEqual({ page: 1, page_size: 50 });
});
it('失去权限时移除订阅和迟到回包', async () => {
  let finish!: (arg: ReturnType<typeof page>) => void;
  request.mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  mount();
  grants.value = [];
  await nextTick();
  finish(page());
  await nextTick();
  expect(body()).not.toContain(item.telegram_user_id);
  expect(body()).toContain('无权');
  expect(request).toHaveBeenCalledTimes(1);
});
it('查询失败可重试，无订单读取权时不显示订单操作', async () => {
  grants.value = ['commerce.subscriptions.read'];
  request
    .mockRejectedValueOnce(new Error('模拟加载失败'))
    .mockResolvedValueOnce(page());
  mount();
  await click('重试');
  await vi.waitFor(() => expect(body()).toContain('月度套餐'));
  expect(body()).not.toContain('查看订单');
});

it('分开显示当前和下一档的时段与额度，不能把续订结果提前生效', async () => {
  request.mockResolvedValueOnce(
    page({
      ...item,
      service: 3,
      service_name: '我的提醒',
      service_kind: 'reminder',
      current_starts_at: '2026-12-26T08:00:00Z',
      current_expires_at: '2026-12-27T08:00:00Z',
      current_product_name: '标准卡',
      current_reminder_limit: 10,
      next_starts_at: '2026-12-27T08:00:00Z',
      next_expires_at: '2026-12-28T08:00:00Z',
      next_product_name: '轻量卡',
      next_reminder_limit: 5,
      reminder_limit: 5,
      product_name: '轻量卡',
    }),
  );
  mount();
  await vi.waitFor(() => expect(body()).toContain('我的提醒'));
  expect(body()).toMatch(/当前\s*·\s*标准卡\s*·\s*10\s*条/u);
  expect(body()).toMatch(/下一档\s*·\s*轻量卡\s*·\s*5\s*条/u);
  expect(body()).toContain('2026-12-27 16:00:00');
  expect(body()).toContain('2026-12-28 16:00:00');
});
