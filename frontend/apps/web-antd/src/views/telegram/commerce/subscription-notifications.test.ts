import type {
  SubscriptionGroup,
  SubscriptionNotice,
} from '#/api/commerce-subscription-group';

import { createApp, nextTick, shallowRef } from 'vue';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { button, choose, click } from './commerce-test-helpers';
import SubscriptionNotifications from './subscription-notifications.vue';

const request = vi.hoisted(() => vi.fn());
const admin = shallowRef(true);
const path = '/commerce/subscription-group/';
const chat = '-9007199254740995';
const sender = '9007199254740997';
const version = 'a'.repeat(64);
const group: SubscriptionGroup = {
  version,
  chat_id: chat,
  title: '测试群',
  groups: [
    { title: '测试群', chat_id: chat },
    { title: '其他群', chat_id: '-123' },
  ],
  bots: [
    {
      id: 1,
      name: '甲机器人',
      ready: true,
      reason: '',
      telegram_bot_id: sender,
      last_test: null,
      last_notice: null,
    },
    {
      id: 3,
      name: '乙机器人',
      ready: false,
      reason: '机器人未入群',
      telegram_bot_id: '2200',
      last_test: null,
      last_notice: null,
    },
  ],
};
const pending: SubscriptionNotice = {
  request_id: '00000000-0000-4000-8000-000000000000',
  attempts: 0,
  created_at: '2025-01-01T10:01:00Z',
  finished_at: null,
  detail: '',
  kind: 'test',
  status: 'pending',
};
const page = (info: Partial<SubscriptionGroup> = {}) => ({
  data: { ...group, ...info },
});
const text = () => document.body.textContent;
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) =>
      key === 'commerce.subscriptions.resolve' ||
      (admin.value && key === 'commerce.orders'),
    moduleEnabled: () => true,
    session: { authenticated: true, local_access: false, user: { id: '9' } },
  }),
}));

let unmount: () => void;
function mount() {
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(SubscriptionNotifications);
  app.mount(host);
  unmount = () => app.unmount();
}
beforeEach(() => {
  admin.value = true;
});
afterEach(() => {
  unmount();
  document.body.replaceChildren();
  request.mockReset();
});

it(
  '选择管理群、复核原群及解除均需确认，保留长整型群号及最新版本',
  async () => {
    const next = 'b'.repeat(64);
    request
      .mockResolvedValueOnce(page({ chat_id: null, title: '', bots: [] }))
      .mockResolvedValueOnce(page({ version: next }))
      .mockResolvedValueOnce(page({ version: next }))
      .mockResolvedValueOnce(page({ chat_id: null, title: '', bots: [] }));
    mount();
    await vi.waitFor(() => expect(text()).toContain('未绑定管理群'));
    await choose('选择管理群', `测试群 · ${chat}`);
    await click('绑定管理群');
    expect(request).toHaveBeenCalledTimes(1);
    await click('确认绑定');
    expect(request.mock.calls[1]?.[0]).toMatchObject({
      url: path,
      method: 'PATCH',
      data: { version, chat_id: chat },
    });
    await click('重新核对机器人');
    await click('确认绑定');
    expect(request.mock.calls[2]?.[0].data).toEqual({
      version: next,
      chat_id: chat,
    });
    await click('解除绑定');
    expect(text()).toContain('冻结款和待办保留');
    await click('确认解除');
    expect(request.mock.calls[3]?.[0].data).toEqual({
      version: next,
      chat_id: null,
    });
    await vi.waitFor(() => expect(text()).toContain('已解除管理群绑定'));
  },
);

it('按当前机器人身份确认试发，受理后只显示进度并禁止重复提交', async () => {
  request
    .mockResolvedValueOnce(page())
    .mockImplementationOnce(({ data }) =>
      Promise.resolve({ data: { ...pending, request_id: data.request_id } }),
    );
  mount();
  await vi.waitFor(() => expect(text()).toContain('机器人未入群'));
  expect(
    document.querySelector<HTMLButtonElement>('tr[data-row-key="3"] button')
      ?.disabled,
  ).toBe(true);
  await click('发送测试通知');
  expect(text()).toContain('甲机器人（#1）');
  expect(request).toHaveBeenCalledTimes(1);
  const confirm = button('确认发送');
  confirm?.click();
  confirm?.click();
  await vi.waitFor(() => expect(text()).toContain('等待发送'));
  expect(request).toHaveBeenCalledTimes(2);
  const sent = request.mock.calls[1]?.[0];
  expect(sent).toMatchObject({
    url: `${path}test/`,
    method: 'POST',
    data: { version, bot: 1, telegram_bot_id: sender },
  });
  expect(sent.data.request_id).toMatch(/^[\da-f-]{36}$/u);
  expect(button('发送测试通知')?.disabled).toBe(true);
  expect(text()).not.toContain('Telegram 已受理');
  request.mockResolvedValueOnce(
    page({
      bots: group.bots.map((bot) =>
        bot.id === 1
          ? {
              ...bot,
              last_test: {
                ...pending,
                request_id: sent.data.request_id,
                status: 'sent',
              },
            }
          : bot,
      ),
    }),
  );
  await click('刷新进度');
  await vi.waitFor(() => expect(text()).toContain('Telegram 已受理'));
});

it('服务端试发结果未知时必须先核对实收，每次确认都重新勾选', async () => {
  request.mockResolvedValueOnce(page({
    bots: group.bots.map((bot) => ({
      ...bot,
      last_test: { ...pending, status: 'unknown' },
    })),
  }));
  mount();
  await click('发送测试通知');
  expect(button('确认发送')?.disabled).toBe(true);
  document.querySelector<HTMLInputElement>('input[type=checkbox]')?.click();
  await nextTick();
  expect(button('确认发送')?.disabled).toBe(false);
  await click('取消');
  await click('发送测试通知');
  expect(button('确认发送')?.disabled).toBe(true);
  expect(request).toHaveBeenCalledTimes(1);
});

it('试发响应未知时核对记录，复核同一版本后复用原请求编号', async () => {
  request
    .mockResolvedValueOnce(page())
    .mockRejectedValueOnce(new Error('timeout'))
    .mockResolvedValueOnce(page())
    .mockImplementationOnce(({ data }) =>
      Promise.resolve({ data: { ...pending, request_id: data.request_id } }),
    );
  mount();
  await click('发送测试通知');
  await click('确认发送');
  await vi.waitFor(() => expect(text()).toContain('未能确认提交结果'));
  expect(button('确认发送')).toBeUndefined();
  await click('刷新进度');
  await click('重试原请求');
  await click('确认发送');
  expect(request.mock.calls[3]?.[0].data).toEqual(
    request.mock.calls[1]?.[0].data,
  );
});

it('旧绑定冲突后丢弃旧状态，资金专员无权查看，撤权后晚到结果无效', async () => {
  let finish!: (v: unknown) => void;
  request
    .mockResolvedValueOnce(page())
    .mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: {} },
    })
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
  mount();
  await click('解除绑定');
  await click('确认解除');
  await vi.waitFor(() => expect(text()).toContain('管理群或机器人已变化'));
  expect(text()).not.toContain('甲机器人');
  await click('刷新进度');
  admin.value = false;
  await nextTick();
  finish(page());
  await vi.waitFor(() => expect(text()).toContain('具名员工超级管理员'));
  expect(text()).not.toContain('甲机器人');
  expect(request).toHaveBeenCalledTimes(3);
});
