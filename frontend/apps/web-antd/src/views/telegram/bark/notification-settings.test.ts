import type {
  BarkContentMode,
  TelegramUser,
  UserNotificationSettings,
} from '#/api/telegram-directory';

import { createApp, defineComponent, h, nextTick, shallowRef } from 'vue';

import { message } from 'ant-design-vue';
import { afterEach, expect, it, vi } from 'vitest';

import { BotApiError } from '#/api/bot-api-error';

import NotificationSettings from './notification-settings.vue';

const api = vi.hoisted(() => ({
  getUserNotificationSettingsApi: vi.fn(),
  updateUserNotificationSettingsApi: vi.fn(),
}));
const moduleEnabled = vi.hoisted(() => vi.fn((_key: string) => true));

vi.mock('#/api/telegram-directory', () => api);
vi.mock('#/store', () => ({ useAuthStore: () => ({ moduleEnabled }) }));
vi.mock('#/api/request', () => ({ requestClient: {} }));

// 保留真实弹窗、表单和传送节点。测试中切换用户会立即卸载，不能留下访问旧文档的入场回调。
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

const bot = { id: 101, name: '主要机器人' };
const user: TelegramUser = {
  bot: bot.id,
  bot_name: bot.name,
  first_name: '测试用户',
  first_seen_at: null,
  id: 1,
  is_active: true,
  is_bot: false,
  language_code: '',
  last_name: '',
  last_seen_at: null,
  message_count: 1,
  telegram_id: 42,
  username: 'safe_id',
};

let unmount: (() => void) | undefined;

function mountSettings() {
  const selected = shallowRef<TelegramUser | undefined>(user);
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp({
    render() {
      const target = selected.value;
      return target
        ? h(NotificationSettings, {
            key: `${target.bot}:${target.id}`,
            user: target,
            onClose: () => {
              selected.value = undefined;
            },
          })
        : null;
    },
  });
  app.mount(host);
  unmount = () => app.unmount();
  return selected;
}

afterEach(() => {
  unmount?.();
  unmount = undefined;
  message.destroy();
  document.body.replaceChildren();
  vi.resetAllMocks();
});

const subscription = {
  address: 'TExample',
  address_enabled: true,
  bandwidth_threshold: '1',
  energy_threshold: '9007199254740993',
  id: 39,
  incoming_only: false,
  resource_enabled: true,
  transfer_enabled: true,
  trx_threshold: '1',
  usdt_threshold: '0.000001',
};
const notifications: UserNotificationSettings = {
  revision: 'v1',
  subscriptions: [subscription],
  switches: {
    authorization: true,
    permission: true,
    private: true,
    resource: true,
    transfer: true,
    trc10: true,
    usdt_freeze: false,
  },
};

function button(label: string) {
  const element = [...document.querySelectorAll('button')].find(
    (item) => item.textContent?.replaceAll(/\s+/gu, '') === label,
  );
  if (!element) throw new Error(`找不到按钮 ${label}`);
  return element;
}

function field(label: string) {
  const element = document.querySelector<HTMLInputElement>(
    `[role="dialog"] input[aria-label="${label}"]`,
  );
  if (!element) throw new Error(`找不到输入框 ${label}`);
  return element;
}

function barkChoice(mode: BarkContentMode) {
  const input = document.querySelector<HTMLInputElement>(
    `[role="radiogroup"][aria-label="推送内容"] input[value="${mode}"]`,
  );
  if (!input) throw new Error(`找不到 Bark 推送内容选项 ${mode}`);
  return input;
}

async function input(label: string, value: string) {
  const element = field(label);
  element.value = value;
  element.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
}

function toggle(label: string, scope: ParentNode = document) {
  const element = scope.querySelector<HTMLButtonElement>(
    `button[aria-label="${label}"]`,
  );
  if (!element) throw new Error(`找不到开关 ${label}`);
  return element;
}

it('按用户和机器人提交修改的开关及地址参数，保留阈值精度并禁止重复保存', async () => {
  api.getUserNotificationSettingsApi.mockResolvedValue({
    ...notifications,
    subscriptions: [
      subscription,
      {
        ...subscription,
        id: 40,
        address: 'TPaused',
        address_enabled: false,
        resource_enabled: false,
      },
    ],
  });
  let finish!: () => void;
  api.updateUserNotificationSettingsApi.mockReturnValue(
    new Promise<void>((resolve) => {
      finish = resolve;
    }),
  );
  mountSettings();
  await vi.waitFor(() =>
    expect(field('能量阈值').value).toBe('9007199254740993'),
  );
  expect(api.getUserNotificationSettingsApi).toHaveBeenCalledWith(
    user.id,
    bot.id,
    expect.any(AbortSignal),
  );
  // 旧服务器不会返回 bark_content，保留原先的通知类别和阈值功能。
  expect(document.body.textContent).not.toContain('Bark 私聊推送内容');
  expect(button('保存').disabled).toBe(true);
  const paused = document.querySelector('section[aria-label="TPaused"]');
  if (!paused) throw new Error('未显示已暂停的订阅');
  expect(toggle('资源监听', paused).disabled).toBe(true);
  expect(toggle('USDT 冻结预警与结果').getAttribute('aria-checked')).toBe(
    'false',
  );
  toggle('USDT 冻结预警与结果').click();
  toggle('仅提醒入账').click();
  toggle('转账监听').click();
  for (const value of ['0', '1.1234567', '9223372036854.775808']) {
    await input('TRX 阈值', value);
    expect(button('保存').disabled).toBe(true);
  }
  await input('TRX 阈值', '9223372036854.775807');
  await input('带宽阈值', '0');
  await input('能量阈值', '9223372036854775808');
  expect(button('保存').disabled).toBe(true);
  await input('能量阈值', '9223372036854775807');
  button('保存').click();
  button('保存').click();
  await nextTick();
  expect(field('TRX 阈值').disabled).toBe(true);
  expect(api.updateUserNotificationSettingsApi).toHaveBeenCalledExactlyOnceWith(
    user.id,
    bot.id,
    {
      revision: 'v1',
      switches: { usdt_freeze: true },
      subscriptions: [
        {
          id: subscription.id,
          bandwidth_threshold: '0',
          energy_threshold: '9223372036854775807',
          incoming_only: true,
          transfer_enabled: false,
          trx_threshold: '9223372036854.775807',
        },
      ],
    },
  );
  finish();
  await vi.waitFor(() =>
    expect(document.querySelector('[role="dialog"]')).toBeNull(),
  );
});

it('Bark 内容变更仅提交目标模式，遇到冲突保留草稿并可撤销重载后的待确认申请', async () => {
  const saved = {
    ...notifications,
    subscriptions: [],
    bark_content: { mode: 'private', pending: null },
  };
  api.getUserNotificationSettingsApi
    .mockResolvedValueOnce(saved)
    .mockResolvedValueOnce({
      ...saved,
      revision: 'v2',
      bark_content: { mode: 'private', pending: 'summary' },
    });
  api.updateUserNotificationSettingsApi
    .mockRejectedValueOnce(new BotApiError(409, '已过期'))
    .mockResolvedValueOnce({ ...saved, revision: 'v3' });
  mountSettings();
  await vi.waitFor(() => expect(barkChoice('private').checked).toBe(true));
  expect(button('保存').disabled).toBe(true);
  expect(document.body.textContent).toContain('隐藏发送者及正文');
  barkChoice('full').click();
  await nextTick();
  expect(document.body.textContent).toContain('最多 1000 字');
  expect(document.body.textContent).toContain('疑似验证码仅提示时间');
  expect(document.body.textContent).toContain('需本人在 /bark 确认');
  button('保存').click();
  await vi.waitFor(() => expect(barkChoice('full').disabled).toBe(true));
  expect(barkChoice('full').checked).toBe(true);
  expect(api.updateUserNotificationSettingsApi).toHaveBeenCalledExactlyOnceWith(
    user.id,
    bot.id,
    {
      revision: 'v1',
      bark_content: 'full',
    },
  );
  (await vi.waitFor(() => button('重新加载'))).click();
  await vi.waitFor(() => expect(barkChoice('summary').checked).toBe(true));
  expect(document.body.textContent).toContain('当前模式 · 隐私');
  expect(document.body.textContent).toContain('待本人确认 · 摘要');
  expect(button('保存').disabled).toBe(true);
  barkChoice('private').click();
  await nextTick();
  expect(document.body.textContent).toContain('撤销待确认的申请');
  button('保存').click();
  await vi.waitFor(() =>
    expect(document.querySelector('[role="dialog"]')).toBeNull(),
  );
  expect(api.updateUserNotificationSettingsApi).toHaveBeenLastCalledWith(
    user.id,
    bot.id,
    { revision: 'v2', bark_content: 'private' },
  );
});

it('Bark 摘要可以和私聊总开关单独设置，扩大内容范围显示待本人确认', async () => {
  api.getUserNotificationSettingsApi.mockResolvedValue({
    ...notifications,
    switches: { ...notifications.switches, private: false },
    bark_content: { mode: 'private', pending: null },
  });
  api.updateUserNotificationSettingsApi.mockResolvedValue({
    ...notifications,
    bark_content: { mode: 'private', pending: 'summary' },
  });
  mountSettings();
  (await vi.waitFor(() => barkChoice('summary'))).click();
  await nextTick();
  expect(document.body.textContent).toContain('发送者名称、时间和消息类型');
  expect(toggle('私聊第三方提醒').getAttribute('aria-checked')).toBe('false');
  button('保存').click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('等待本人在 /bark 确认'),
  );
  expect(api.updateUserNotificationSettingsApi).toHaveBeenCalledExactlyOnceWith(
    user.id,
    bot.id,
    {
      revision: 'v1',
      bark_content: 'summary',
    },
  );
});

it.each(['bark', 'accounts'])(
  '关闭 %s 后不再提交被隐藏的推送内容草稿',
  async (module) => {
    const enabled = shallowRef(true);
    moduleEnabled.mockImplementation((key) => key !== module || enabled.value);
    api.getUserNotificationSettingsApi.mockResolvedValue({
      ...notifications,
      bark_content: { mode: 'full', pending: null },
    });
    api.updateUserNotificationSettingsApi.mockResolvedValue(notifications);
    mountSettings();
    (await vi.waitFor(() => barkChoice('summary'))).click();
    await nextTick();
    expect(document.body.textContent).toContain('保存后立即');
    expect(button('保存').disabled).toBe(false);
    enabled.value = false;
    await nextTick();
    expect(document.body.textContent).not.toContain('Bark 私聊推送内容');
    expect(button('保存').disabled).toBe(true);
    toggle('私聊第三方提醒').click();
    await nextTick();
    button('保存').click();
    expect(
      api.updateUserNotificationSettingsApi,
    ).toHaveBeenCalledExactlyOnceWith(user.id, bot.id, {
      revision: 'v1',
      switches: { private: false },
    });
  },
);

it('冲突时保留草稿，重新加载后可在无订阅时只修改通知类别', async () => {
  api.getUserNotificationSettingsApi
    .mockResolvedValueOnce(notifications)
    .mockResolvedValueOnce({
      ...notifications,
      subscriptions: [],
      revision: 'v2',
    });
  api.updateUserNotificationSettingsApi.mockRejectedValueOnce(
    new BotApiError(409, '过期'),
  );
  mountSettings();
  await vi.waitFor(() => expect(field('USDT 阈值').value).toBe('0.000001'));
  await input('USDT 阈值', '.5');
  button('保存').click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('重新加载会替换当前草稿'),
  );
  expect(field('USDT 阈值').value).toBe('.5');
  expect(field('USDT 阈值').disabled).toBe(true);
  button('重新加载').click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('尚未在此机器人订阅地址'),
  );
  toggle('私聊第三方提醒').click();
  await nextTick();
  button('保存').click();
  await vi.waitFor(() =>
    expect(api.updateUserNotificationSettingsApi).toHaveBeenLastCalledWith(
      user.id,
      bot.id,
      {
        revision: 'v2',
        switches: { private: false },
      },
    ),
  );
});

it('切换机器人与用户后取消原请求，重试当前用户时忽略旧回包', async () => {
  let finish!: (data: UserNotificationSettings) => void;
  api.getUserNotificationSettingsApi
    .mockReturnValueOnce(
      new Promise<UserNotificationSettings>((resolve) => {
        finish = resolve;
      }),
    )
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce({
      ...notifications,
      bark_content: null,
      subscriptions: [],
    });
  const selected = mountSettings();
  await vi.waitFor(() =>
    expect(api.getUserNotificationSettingsApi).toHaveBeenCalledOnce(),
  );
  const firstSignal = api.getUserNotificationSettingsApi.mock.calls[0]?.[2];
  const other = {
    ...user,
    bot: 202,
    bot_name: '另一机器人',
    id: 2,
    telegram_id: '9007199254740993',
  };
  selected.value = other;
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('通知参数加载失败'),
  );
  expect(firstSignal.aborted).toBe(true);
  button('重新加载').click();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('尚未在此机器人订阅地址'),
  );
  finish({ ...notifications, bark_content: { mode: 'full', pending: null } });
  await nextTick();
  expect(document.body.textContent).toContain(other.telegram_id);
  expect(document.body.textContent).not.toContain(subscription.address);
  expect(document.body.textContent).toContain('暂无可配置的设备');
  expect(document.querySelector('[aria-label="推送内容"]')).toBeNull();
  expect(api.getUserNotificationSettingsApi).toHaveBeenLastCalledWith(
    other.id,
    other.bot,
    expect.any(AbortSignal),
  );
  const currentSignal = api.getUserNotificationSettingsApi.mock.calls[2]?.[2];
  selected.value = undefined;
  await nextTick();
  expect(currentSignal.aborted).toBe(true);
  expect(document.querySelector('[role="dialog"]')).toBeNull();
});
