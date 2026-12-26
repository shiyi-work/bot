import type { SubscriptionCaseDetail } from '#/api/commerce-subscription-cases';

import { createApp, nextTick, shallowRef } from 'vue';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { button, click, input } from './commerce-test-helpers';
import SubscriptionCases from './subscription-cases.vue';

const request = vi.hoisted(() => vi.fn());
const allowed = shallowRef(true);
const disabled = shallowRef(false);
const local = shallowRef(false);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) =>
      allowed.value && key === 'commerce.subscriptions.resolve',
    moduleEnabled: () => !disabled.value,
    get session() {
      return {
        authenticated: !local.value,
        local_access: local.value,
        user: { id: '7' },
      };
    },
  }),
}));

const path = '/commerce/subscription-cases/';
const item: SubscriptionCaseDetail = {
  operation_id: '11111111-2222-4333-8444-555555555555',
  bot: 3,
  bot_name: '测试机器人',
  service_name: '测试服务',
  product_name: '测试年卡',
  amount: '5.000001',
  quantity: 2,
  currency: 'TRX',
  version: 3,
  status: 'manual',
  order_created_at: '2025-01-01T00:00:00Z',
  created_at: '2025-01-01T00:00:00Z',
  deadline: '2025-01-01T02:00:00Z',
  manual_at: '2025-01-01T02:00:00Z',
  resolved_at: null,
  effective_at: null,
  late_result: 'success',
  events: [],
  operator_id: null,
  evidence: '',
  reason: '',
};
const detailUrl = `${path}${item.operation_id}/`;
const page = (rows = [item]) => ({
  data: { count: rows.length, results: rows },
});
const text = () => document.body.textContent;
let unmount: () => void;

function mount() {
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(SubscriptionCases);
  app.mount(host);
  unmount = () => app.unmount();
}

async function fillEvidence() {
  for (const [name, value] of [
    ['处理原因', '已向服务方核实'],
    ['核实依据', '核验单甲'],
  ] as const) {
    const el = await vi.waitFor(() => {
      const field = document.querySelector<HTMLTextAreaElement>(
        `textarea[aria-label="${name}"]`,
      );
      if (!field) throw new Error('未找到核实材料输入框');
      return field;
    });
    el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();
  }
}

async function verify() {
  const check = document.querySelector<HTMLInputElement>(
    '.ant-modal input[type=checkbox]',
  );
  if (!check) throw new Error('缺少二次核实');
  check.click();
  await nextTick();
}

beforeEach(() => {
  allowed.value = true;
  local.value = false;
  disabled.value = false;
});
afterEach(() => {
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it(
  '仅用资金权限读取原订单，核实金额和时区后只提交一次结算',
  async () => {
    let finish!: (data: unknown) => void;
    request
      .mockResolvedValueOnce(page())
      .mockResolvedValueOnce({ data: item })
      .mockReturnValueOnce(
        new Promise((resolve) => {
          finish = resolve;
        }),
      )
      .mockResolvedValueOnce(page([]));
    mount();
    await click('核实处理');
    await vi.waitFor(() => expect(text()).toContain('收到迟到回执'));
    expect(request.mock.calls[0]?.[0]).toMatchObject({
      url: path,
      params: { page: 1, page_size: 50, status: 'manual' },
    });
    expect(request.mock.calls[1]?.[0].url).toBe(detailUrl);
    await click('核实已开通并结算');
    expect(text()).toContain('请填写处理原因');
    await fillEvidence();
    await input('实际开通时间', '2024-12-31T10:00');
    await click('核实已开通并结算');
    expect(text()).toContain('不能早于下单时间');
    await input('实际开通时间', '2025-01-01T10:30');
    await click('核实已开通并结算');
    expect(text()).toContain('从账面余额扣除 5.000001 TRX');
    expect(button('确认结算')?.disabled).toBe(true);
    expect(request).toHaveBeenCalledTimes(2);
    await verify();
    const submit = button('确认结算');
    submit?.click();
    submit?.click();
    await nextTick();
    expect(request).toHaveBeenCalledTimes(3);
    expect(request.mock.lastCall?.[0]).toMatchObject({
      url: `${detailUrl}resolve/`,
      method: 'POST',
      data: {
        confirmed: true,
        version: 3,
        decision: 'settle',
        reason: '已向服务方核实',
        evidence: '核验单甲',
        effective_at: '2025-01-01T02:30:00.000000Z',
      },
    });
    finish({
      data: {
        ...item,
        status: 'settled',
        version: 4,
        effective_at: '2025-01-01T10:30:00+08:00',
      },
    });
    await vi.waitFor(() => expect(text()).toContain('已结算原冻结款'));
    expect(button('确认结算')).toBeUndefined();
    expect(request.mock.lastCall?.[0].url).toBe(path);
  },
);

it('冻结和迟到回执精确到微秒，核对后保留原生效时刻', async () => {
  const effective = '2025-01-01T00:00:00.123457Z';
  const target = {
    ...item,
    order_created_at: '2025-01-01T00:00:00.123450Z',
    created_at: '2025-01-01T00:00:00.123456Z',
    events: [
      {
        kind: 'late_success',
        version: 3,
        created_at: '2025-01-01T02:01:00Z',
        effective_at: effective,
        operator_id: null,
        evidence: '',
        reason: '',
      },
    ],
  };
  request
    .mockResolvedValueOnce(page([target]))
    .mockResolvedValueOnce({ data: target })
    .mockResolvedValueOnce({
      data: {
        ...target,
        status: 'settled',
        version: 4,
        effective_at: '2025-01-01T08:00:00.123457+08:00',
      },
    })
    .mockResolvedValueOnce(page([]));
  mount();
  await click('核实处理');
  await fillEvidence();
  expect(text()).toContain('08:00:00.123456');
  expect(text()).toContain('08:00:00.123457');
  for (const value of [
    '2025-01-01 08:00:00.123455',
    '2025-01-01 08:00:00.1234571',
    '2025-02-30 08:00:00',
  ]) {
    await input('实际开通时间', value);
    await click('核实已开通并结算');
    expect(button('确认结算')).toBeUndefined();
  }
  await input('实际开通时间', effective);
  await click('核实已开通并结算');
  expect(text()).toContain('实际开通时间 2025-01-01 08:00:00.123457');
  await verify();
  await click('确认结算');
  expect(request.mock.calls[2]?.[0].data.effective_at).toBe(effective);
  await vi.waitFor(() => expect(text()).toContain('已结算原冻结款'));
});

it('结算回执与核实时刻相差一微秒时，提示重新读取并拦住重发', async () => {
  request
    .mockResolvedValueOnce(page())
    .mockResolvedValueOnce({ data: item })
    .mockResolvedValueOnce({
      data: {
        ...item,
        status: 'settled',
        version: 4,
        effective_at: '2025-01-01T00:00:00.123450Z',
      },
    })
    .mockResolvedValueOnce(page([]));
  mount();
  await click('核实处理');
  await fillEvidence();
  await input('实际开通时间', '2025-01-01 08:00:00.123451');
  await click('核实已开通并结算');
  await verify();
  await click('确认结算');
  await vi.waitFor(() => expect(text()).toContain('未能确认处理结果'));
  expect(request.mock.calls[2]?.[0].data.effective_at).toBe(
    '2025-01-01T00:00:00.123451Z',
  );
  expect(button('确认结算')).toBeUndefined();
  expect(text()).not.toContain('已结算原冻结款');
});

it.each([409, 503])(
  '解冻无生效时间，遇到 %i 必须重读，不能重发旧决定',
  async (status) => {
    request
      .mockResolvedValueOnce(page())
      .mockResolvedValueOnce({ data: item })
      .mockRejectedValueOnce({
        isAxiosError: true,
        response: { status, data: {} },
      })
      .mockResolvedValueOnce(page([]))
      .mockResolvedValueOnce({
        data: { ...item, status: 'released', version: 4 },
      });
    mount();
    await click('核实处理');
    await fillEvidence();
    await click('核实未开通并解冻');
    expect(text()).toContain('不产生扣款或退款流水');
    await verify();
    await click('确认解冻');
    await vi.waitFor(() =>
      expect(text()).toContain(
        status === 409 ? '订单状态已变化' : '未能确认处理结果',
      ),
    );
    expect(request.mock.calls[2]?.[0].data).toEqual({
      confirmed: true,
      version: 3,
      decision: 'release',
      reason: '已向服务方核实',
      evidence: '核验单甲',
    });
    expect(button('确认解冻')).toBeUndefined();
    await click('重新读取');
    await vi.waitFor(() => expect(text()).toContain('已解冻并释放预留库存'));
    expect(
      request.mock.calls.filter(([call]) => call.method === 'POST'),
    ).toHaveLength(1);
  },
);

it('机器人或原冻结金额不一致时拒绝显示操作表单', async () => {
  request
    .mockResolvedValueOnce(page())
    .mockResolvedValueOnce({ data: { ...item, bot: 9, amount: '10' } });
  mount();
  await click('核实处理');
  await vi.waitFor(() => expect(text()).toContain('冻结信息不符'));
  expect(button('核实已开通并结算')).toBeUndefined();
});

it('撤销资金权限后立即清空待办及确认框，恢复权限也不沿用旧决定', async () => {
  request
    .mockResolvedValueOnce(page())
    .mockResolvedValueOnce({ data: item })
    .mockResolvedValueOnce(page([]));
  mount();
  await click('核实处理');
  await fillEvidence();
  await click('核实未开通并解冻');
  await verify();
  allowed.value = false;
  await vi.waitFor(() => expect(text()).not.toContain(item.operation_id));
  expect(button('确认解冻')).toBeUndefined();
  allowed.value = true;
  await vi.waitFor(() => expect(text()).toContain('暂无符合条件'));
  expect(
    request.mock.calls.filter(([call]) => call.method === 'POST'),
  ).toHaveLength(0);
});

it('切换机器人筛选时忽略旧回包，模块停用或本机免登录时不再取数', async () => {
  let finish!: (data: unknown) => void;
  request
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    )
    .mockResolvedValueOnce(page([{ ...item, bot: 5, product_name: '新套餐' }]));
  mount();
  await input('机器人编号', '5');
  await input('搜索异常订单', ' 新套餐 ');
  await click('搜索');
  await vi.waitFor(() => expect(text()).toContain('新套餐'));
  expect(request.mock.lastCall?.[0].params).toMatchObject({
    bot: 5,
    search: '新套餐',
    status: 'manual',
  });
  finish(page());
  await nextTick();
  disabled.value = true;
  await nextTick();
  expect(text()).not.toContain(item.operation_id);
  local.value = true;
  disabled.value = false;
  await nextTick();
  expect(request).toHaveBeenCalledTimes(2);
});
