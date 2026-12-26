import type { CommerceProduct } from '#/api/commerce-products';
import type { CommerceService } from '#/api/commerce-services';

import { createApp, nextTick, shallowRef } from 'vue';

import { afterEach, assert, beforeEach, expect, it, vi } from 'vitest';

import { button, choose, click, input } from './commerce-test-helpers';
import Products from './products.vue';

const request = vi.hoisted(() => vi.fn());
const authenticated = shallowRef(true);
const enabled = shallowRef(true);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: () => true,
    moduleEnabled: (name: string) => name !== 'subscriptions' || enabled.value,
    get session() {
      return {
        authenticated: authenticated.value,
        user: authenticated.value ? { id: '7' } : null,
      };
    },
  }),
}));

const service: CommerceService = {
  id: 8,
  key: 'daily',
  name: '私人提醒',
  bot: 42,
  bot_name: '演示商城',
  telegram_bot_id: '9007199254740993',
  description: '',
  kind: 'reminder',
  enabled: true,
  external_ready: false,
  created_at: '2026-01-01T00:00:00Z',
  revision: 'initial',
};
const product: CommerceProduct = {
  id: 1,
  name: '标准日卡',
  bot: service.bot,
  bot_name: service.bot_name,
  telegram_bot_id: service.telegram_bot_id,
  service: service.id,
  service_kind: service.kind,
  service_name: service.name,
  service_enabled: true,
  service_telegram_bot_id: service.telegram_bot_id,
  subscription_days: 1,
  reminder_limit: 10,
  position: 1,
  row: 1,
  cdk_enabled: false,
  currency: 'TRX',
  description: '',
  enabled: false,
  price: '1',
  stock: 50,
  sort_order: 0,
  version: 'v1',
};
const path = '/commerce/products/';
const servicesPath = '/commerce/services/';
const batchPath = path + 'batch-publish/';
let products: CommerceProduct[];
let services: CommerceService[];
const page = (results: unknown[]) => ({
  data: { count: results.length, results, next: null, previous: null },
});
const writes = () =>
  request.mock.calls
    .map(([config]) => config)
    .filter((config) => config.method);
const checks = () => [
  ...document.querySelectorAll<HTMLInputElement>('.products [type=checkbox]'),
];
const text = () => document.body.textContent;
let unmount: () => void;

function mount() {
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(Products);
  app.mount(host);
  unmount = () => app.unmount();
}

beforeEach(() => {
  authenticated.value = true;
  enabled.value = true;
  products = [product];
  services = [service];
  request.mockImplementation(({ url, method, data, params }) => {
    if (url === '/commerce/recharge-bots/')
      return page([
        {
          id: service.bot,
          name: service.bot_name,
          telegram_bot_id: service.telegram_bot_id,
        },
      ]);
    if (url === path + 'next-slot/')
      return { data: { bot: params.bot, row: 2, position: 1 } };
    if (url === servicesPath && method === 'POST')
      return { data: { ...service, ...data } };
    if (url === servicesPath) return page(services);
    if (url === servicesPath + '8/')
      return { data: { ...service, ...data, revision: 'new' } };
    if (url === path + '1/') return { data: products[0] };
    if (url === path && method === 'POST')
      return { data: { ...product, ...data } };
    if (url === path) return page(products);
    throw new Error('未定义的测试接口');
  });
});

afterEach(() => {
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it('免登录与订阅停用时不允许配置服务及关联套餐，普通商品仍可管理', async () => {
  authenticated.value = false;
  mount();
  await vi.waitFor(() => expect(button('编辑')?.disabled).toBe(true));
  expect(button('订阅服务')).toBeUndefined();
  expect(button('添加商品')).toBeDefined();
  authenticated.value = true;
  enabled.value = false;
  await nextTick();
  expect(button('订阅服务')).toBeUndefined();
  expect(checks()).toHaveLength(0);
  expect(writes()).toHaveLength(0);
});

it('空服务列表允许创建，使用精确 Telegram 身份并按编号重试', async () => {
  services = [];
  mount();
  await click('订阅服务');
  await vi.waitFor(() => expect(text()).toContain('暂无服务'));
  await click('新增服务');
  await choose('选择机器人', '演示商城 · #42');
  await vi.waitFor(() => expect(text()).toContain(service.telegram_bot_id));
  await input('服务编号', '提醒');
  await input('服务名称', '私人提醒');
  await click('保存服务');
  expect(text()).toContain('服务编号仅支持');
  expect(writes()).toHaveLength(0);
  await input('服务编号', 'daily');
  request.mockRejectedValueOnce(new Error('超时'));
  await click('保存服务');
  services = [service];
  await click('重试原请求');
  await vi.waitFor(() => expect(button('编辑服务')).toBeDefined());
  expect(writes()[0]).toMatchObject({
    method: 'POST',
    url: servicesPath,
    data: {
      key: 'daily',
      name: '私人提醒',
      bot: 42,
      telegram_bot_id: service.telegram_bot_id,
      kind: 'reminder',
      enabled: true,
    },
  });
  expect(writes()[1].data).toEqual(writes()[0].data);
});

it('改服务只提交可写字段和版本，冲突后返回列表核对', async () => {
  mount();
  await click('订阅服务');
  await click('编辑服务');
  await vi.waitFor(() => expect(text()).toContain(service.telegram_bot_id));
  await input('服务名称', '周期提醒');
  request.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 409, data: { detail: '服务版本变化' } },
  });
  await click('保存服务');
  await vi.waitFor(() => expect(text()).toContain('服务版本变化'));
  expect(button('保存服务')?.disabled).toBe(true);
  expect(writes()[0].data).toEqual({
    name: '周期提醒',
    bot: 42,
    description: '',
    enabled: true,
    revision: 'initial',
  });
  await click('返回列表');
  await vi.waitFor(() => expect(button('编辑服务')).toBeDefined());
});

it('从服务添加套餐会固定所属机器人，限额必须为正整数，默认下架', async () => {
  mount();
  await click('订阅服务');
  await click('添加套餐');
  await vi.waitFor(() => expect(button('保存')?.disabled).toBe(false));
  await input('商品名称', '轻量日卡');
  await input('单价', '0.5');
  await input('库存', '50');
  await choose('计价币种', 'TRX');
  for (const bad of ['0', '1.5', '10001']) {
    await input('同时启用的提醒上限', bad);
    await click('保存');
    expect(text()).toContain('1 至 10000');
  }
  expect(writes()).toHaveLength(0);
  await input('同时启用的提醒上限', '5');
  await click('保存');
  await vi.waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0].data).toMatchObject({
    bot: 42,
    name: '轻量日卡',
    service: 8,
    reminder_limit: 5,
    enabled: false,
    stock: 50,
    currency: 'TRX',
    price: '0.5',
    subscription_days: 1,
  });
});

it('外部草稿、过期身份和停用服务不能被选中上架', async () => {
  services = [{ ...service, kind: 'external', enabled: false }];
  products = [
    { ...product, service_kind: 'external', service_enabled: false },
    { ...product, id: 2, service_telegram_bot_id: '1' },
    { ...product, id: 3, service_enabled: false },
  ];
  mount();
  await vi.waitFor(() => expect(text()).toContain('外部服务待接入'));
  expect(text()).toContain('服务已停用');
  expect(text()).toContain('机器人身份已变更');
  expect(checks()).toHaveLength(0);
  expect(button('上架')?.disabled).toBe(true);
  await click('订阅服务');
  await click('添加套餐');
  await vi.waitFor(() => expect(text()).toContain('仅可保存下架套餐'));
  for (const field of ['上架销售', '商品码兑换']) {
    expect(
      document.querySelector<HTMLButtonElement>(`[aria-label="${field}"]`)
        ?.disabled,
    ).toBe(true);
  }
  expect(
    document.querySelector('[aria-label="同时启用的提醒上限"]'),
  ).toBeNull();
});

it('四款跨机器人一次上架，双击只发一次，超时原样重放', async () => {
  products = [1, 2, 3, 4].map((id) => ({
    ...product,
    id,
    bot: id < 3 ? 42 : 43,
    version: `v${id}`,
  }));
  mount();
  await vi.waitFor(() => expect(checks()).toHaveLength(4));
  for (const node of checks()) node.click();
  await click('批量上架');
  expect(text()).toContain('2 台机器人');
  const first = Promise.withResolvers<never>();
  request.mockReturnValueOnce(first.promise);
  const confirm = button('确认上架全部');
  assert(confirm);
  confirm.click();
  confirm.click();
  expect(writes()).toHaveLength(1);
  first.reject(new Error('失去回执'));
  request.mockResolvedValueOnce({
    data: { published: [1, 2, 3, 4], replayed: true },
  });
  await click('重试原请求');
  await vi.waitFor(() => expect(button('批量上架')).toBeUndefined());
  expect(writes()[0]).toMatchObject({
    url: batchPath,
    method: 'POST',
    data: {
      items: products.map(({ id, bot, version }) => ({ id, bot, version })),
      request_id: expect.any(String),
    },
  });
  expect(writes()[1].data).toEqual(writes()[0].data);
});

it('确认批量上架时丢失权限，原按钮不能继续发出请求', async () => {
  mount();
  await vi.waitFor(() => expect(checks()).toHaveLength(1));
  checks()[0]?.click();
  await click('批量上架');
  const confirm = button('确认上架全部');
  assert(confirm);
  enabled.value = false;
  confirm.click();
  await nextTick();
  expect(writes()).toHaveLength(0);
  expect(button('批量上架')).toBeUndefined();
});

it('预留已满的套餐不可批量上架，编辑库存下限包含预留数量', async () => {
  products = [{ ...product, reserved_stock: 2, stock: 2 }];
  mount();
  await vi.waitFor(() => expect(text()).toContain('已预留 2'));
  expect(checks()).toHaveLength(0);
  await click('编辑');
  await vi.waitFor(() =>
    expect(document.querySelector('[aria-label="库存"]')).not.toBeNull(),
  );
  await input('库存', '1');
  await click('保存');
  expect(text()).toContain('库存不能低于已预留的份数');
  expect(writes()).toHaveLength(0);
});

it('批次冲突后只允许重新读取，确认使用最新版本', async () => {
  mount();
  const select = async () => {
    await vi.waitFor(() => expect(checks()).toHaveLength(1));
    checks()[0]?.click();
    await click('批量上架');
  };
  await select();
  request.mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 409, data: { detail: '套餐价格已变化' } },
  });
  await click('确认上架全部');
  await vi.waitFor(() => expect(text()).toContain('套餐价格已变化'));
  expect(button('重试原请求')).toBeUndefined();
  products = [{ ...product, price: '1.1', version: 'v2' }];
  await click('关闭并刷新');
  await vi.waitFor(() => expect(text()).toContain('1.1'));
  await select();
  request.mockResolvedValueOnce({ data: { published: [1], replayed: false } });
  await click('确认上架全部');
  await vi.waitFor(() => expect(button('批量上架')).toBeUndefined());
  expect(writes()[1].data.items).toEqual([{ bot: 42, id: 1, version: 'v2' }]);
  expect(writes()[1].data.request_id).not.toBe(writes()[0].data.request_id);
});
