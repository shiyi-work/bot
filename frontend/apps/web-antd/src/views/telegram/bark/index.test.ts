import type { PrivateNoticeOverview } from '#/api/private-notices';
import type { TelegramBot } from '#/api/telegram-bots';

import { createApp, nextTick, ref } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { afterEach, expect, it, vi } from 'vitest';

import BarkPage from './index.vue';

const request = vi.hoisted(() => vi.fn());
const auth = vi.hoisted(() => ({
  can: vi.fn<(capability: string) => boolean>(() => true),
  moduleEnabled: vi.fn<(key: string) => boolean>(() => true),
}));

vi.mock('#/store', () => ({ useAuthStore: () => auth }));
vi.mock('#/api/request', () => ({
  requestClient: { instance: { request } },
}));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));

const bot: TelegramBot = {
  button_count: 0,
  clone_count: 0,
  clone_enabled: true,
  cloned_from: null,
  created_at: '',
  credential_configured: true,
  credential_source: 'stored',
  enabled: true,
  id: 1,
  inline_buttons_visible: true,
  name: '测试机器人',
  reply_keyboard_visible: true,
  telegram_id: '123',
  telegram_name: '测试机器人',
  token_env_var: null,
  updated_at: '',
  username: 'test_bot',
  welcome_enabled: true,
  welcome_message: '',
};

const overview: PrivateNoticeOverview = {
  bark_network_enabled: false,
  bark_worker_enabled: true,
  channels: [
    { channel: 'bark', enabled: 2, failed_24h: 1, pending: 1, sent_24h: 4 },
  ],
  connections: 2,
  last_delivery_at: null,
  network_enabled: false,
  subscribers: 1,
};
const runtime = {
  account_network_enabled: true,
  listener_running: false,
  network_enabled: true,
  worker_running: true,
};

let unmount: (() => void) | undefined;

function mountPage() {
  const host = document.createElement('div');
  document.body.append(host);
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', alias: '/admin/settings', component: BarkPage }],
  });
  const app = createApp(BarkPage).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return host;
}

afterEach(() => {
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  request.mockReset();
  auth.can.mockReset();
  auth.moduleEnabled.mockReset();
  vi.unstubAllGlobals();
});

it('旧目录开关不限制 Bark 私聊入口、Bot 链接和脱敏投递状态', async () => {
  auth.moduleEnabled.mockImplementation((key) => key !== 'directory');
  request.mockImplementation((config) => {
    if (config.url === '/bark/runtime-status/') return { data: runtime };
    if (config.url === '/private-notices/overview/') {
      return { data: overview };
    }
    if (config.url === '/bots/') {
      return { data: { count: 1, next: null, previous: null, results: [bot] } };
    }
    throw new Error(`unexpected URL ${config.url}`);
  });
  const host = mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('测试机器人'));
  expect(host.textContent).toContain('设备设置入口');
  expect(host.textContent).toContain('发送 /bark');
  expect(host.textContent).toContain('点击「设置设备密钥」');
  expect(host.textContent).toContain('10 分钟内');
  expect(host.textContent).toContain('请勿将密钥发给客服');
  expect(host.querySelector('a[href="https://t.me/test_bot"]')).not.toBeNull();
  expect(host.textContent).toContain('Bark 私聊推送内容');
  expect(host.textContent).toContain('须由本人在 /bark 中确认');
  expect(host.querySelector('a[href^="/admin/telegram-users"]')).toBeNull();
  expect(host.querySelector('[aria-label="选择机器人"]')).not.toBeNull();
  expect(host.textContent).toContain('个人投递运行中');
  expect(host.textContent).not.toContain('推送开关');
  expect(host.textContent).toContain('私聊监听未就绪');
  expect(host.textContent).toContain('秘书模式 Bark 投递状态');
  expect(host.textContent).not.toContain('Bark 网络已关闭');
  expect(host.textContent).toContain('已启用绑定2');
  expect(host.textContent).toContain('不会在后台展示或保存为可读文本');
  expect(host.querySelector('input[type="password"]')).toBeNull();
});

it('关闭机器人轮询时隐藏私聊命令和直达链接，保留后台管理和独立投递状态', async () => {
  const canManage = ref(false);
  auth.can.mockImplementation(
    (key) => key !== 'modules.manage' || canManage.value,
  );
  auth.moduleEnabled.mockImplementation((key) => key !== 'telegram');
  request.mockImplementation(({ url }) => {
    if (url === '/bark/runtime-status/') return { data: runtime };
    if (url === '/private-notices/overview/') return { data: overview };
    return { data: { count: 0, next: null, results: [] } };
  });
  const host = mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('个人投递运行中'));
  expect(host.textContent).toContain('机器人轮询与投递已关闭');
  expect(host.textContent).toContain('请联系管理员开启机器人轮询与投递');
  expect(host.textContent).not.toContain('请先在模块管理中开启');
  canManage.value = true;
  await nextTick();
  expect(host.textContent).toContain('请先在模块管理中开启');
  expect(host.textContent).not.toContain('请联系管理员开启机器人轮询与投递');
  expect(host.querySelector('.bark-command')).toBeNull();
  expect(host.querySelector('.bark-bot-list')).toBeNull();
  expect(host.querySelector('[aria-label="选择机器人"]')).not.toBeNull();
});

it('关闭秘书模式时仅查询个人 Bark 状态，仍可管理设备和检查账号网络', async () => {
  auth.moduleEnabled.mockImplementation((key) => key !== 'private_notices');
  request.mockImplementation(({ url }) => {
    if (url === '/bark/runtime-status/') {
      return { data: { ...runtime, account_network_enabled: false } };
    }
    return { data: { count: 0, next: null, results: [] } };
  });
  const host = mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('个人投递运行中'));
  expect(host.textContent).toContain('账号监听暂不可用');
  expect(host.textContent).not.toContain('秘书模式 Bark 投递状态');
  expect(host.textContent).not.toContain('私聊监听运行中');
  expect(host.querySelector('[aria-label="选择机器人"]')).not.toBeNull();
  expect(
    request.mock.calls.some(([c]) => c.url === '/private-notices/overview/'),
  ).toBe(false);
  expect(
    host.querySelector('a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
});

it('秘书模式统计不能代替个人网络状态，读取失败后允许重试', async () => {
  const read = vi
    .fn()
    .mockRejectedValueOnce(new Error('private failure'))
    .mockResolvedValue({
      data: { ...runtime, listener_running: true, worker_running: false },
    });
  request.mockImplementation(({ url }) => {
    if (url === '/bark/runtime-status/') return read();
    if (url === '/private-notices/overview/') return { data: overview };
    return { data: { count: 0, next: null, results: [] } };
  });
  const host = mountPage();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('个人 Bark 推送状态不可用'),
  );
  expect(host.textContent).toContain('秘书模式 Bark 投递状态');
  expect(host.textContent).not.toContain('个人投递运行中');
  expect(host.textContent).not.toContain('private failure');
  host
    .querySelector<HTMLButtonElement>('button[aria-label="刷新 Bark 运行状态"]')
    ?.click();
  await vi.waitFor(() => expect(host.textContent).toContain('个人投递未就绪'));
  expect(host.textContent).not.toContain('个人投递运行中');
});

it.each([
  ['can', 'directory.read'],
  ['can', 'settings.manage'],
  ['moduleEnabled', 'bark'],
] as const)('缺少 %s 的 %s 时隐藏后台推送设置入口', async (check, key) => {
  auth[check].mockImplementation((value) => value !== key);
  request.mockImplementation(({ url }) => ({
    data:
      url === '/bots/'
        ? { count: 1, next: null, previous: null, results: [bot] }
        : overview,
  }));
  const host = mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('测试机器人'));
  expect(host.querySelector('a[href^="/admin/telegram-users"]')).toBeNull();
  expect(host.querySelector('[aria-label="选择机器人"]')).toBeNull();
  expect(host.querySelector('a[href="https://t.me/test_bot"]')).not.toBeNull();
});

it('秘书模式返回 403 时仍可打开 Bot 私聊，不显示虚假统计', async () => {
  request.mockImplementation(({ url }) => {
    if (url === '/bark/runtime-status/')
      return { data: { ...runtime, listener_running: true } };
    if (url === '/bots/') {
      return { data: { count: 1, next: null, previous: null, results: [bot] } };
    }
    throw Object.assign(new Error('private failure'), {
      isAxiosError: true,
      response: { data: { detail: 'private failure' }, status: 403 },
    });
  });
  const host = mountPage();
  await vi.waitFor(() => {
    expect(host.textContent).toContain('无法读取 Bark 状态');
    expect(
      host.querySelector('a[href="https://t.me/test_bot"]'),
    ).not.toBeNull();
  });
  expect(host.textContent).not.toContain('private failure');
  expect(host.textContent).not.toContain('近 24 小时成功');
  expect(host.textContent).not.toContain('没有已同步用户名');
  expect(host.textContent).not.toContain('个人投递暂不可用');
  expect(host.textContent).toContain('私聊监听运行中');
  expect(host.querySelector('[aria-label="选择机器人"]')).not.toBeNull();
});

it('刷新会终止旧的个人状态请求，迟到的旧心跳不会覆盖新开关', async () => {
  let finish!: (result: { data: typeof runtime }) => void;
  const read = vi
    .fn()
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    )
    .mockResolvedValue({ data: { ...runtime, network_enabled: false } });
  request.mockImplementation(({ url }) => {
    if (url === '/bark/runtime-status/') return read();
    if (url === '/private-notices/overview/') return { data: overview };
    return { data: { count: 0, next: null, results: [] } };
  });
  const host = mountPage();
  await vi.waitFor(() => expect(read).toHaveBeenCalledOnce());
  const signal = request.mock.calls.find(
    ([config]) => config.url === '/bark/runtime-status/',
  )?.[0].signal;
  expect(signal?.aborted).toBe(false);
  host
    .querySelector<HTMLButtonElement>('button[aria-label="刷新 Bark 运行状态"]')
    ?.click();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('个人投递暂不可用'),
  );
  expect(signal.aborted).toBe(true);
  finish({ data: runtime });
  await nextTick();
  await nextTick();
  expect(host.textContent).toContain('个人投递暂不可用');
  expect(host.textContent).not.toContain('个人投递运行中');
});

it('个人状态字段不完整时保留未知状态，不用秘书模式开关代替', async () => {
  request.mockImplementation(({ url }) => {
    if (url === '/bark/runtime-status/')
      return { data: { ...runtime, worker_running: 'false' } };
    if (url === '/private-notices/overview/') return { data: overview };
    return { data: { count: 0, next: null, results: [] } };
  });
  const host = mountPage();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('个人 Bark 推送状态不可用'),
  );
  expect(host.textContent).not.toContain('个人投递运行中');
  expect(host.textContent).toContain('秘书模式 Bark 投递状态');
});

it('Bot 列表重试失败时保留投递统计并区分加载失败和空列表', async () => {
  request.mockImplementation(({ url }) => {
    if (url === '/private-notices/overview/') return { data: overview };
    throw new Error('private failure');
  });
  const host = mountPage();
  await vi.waitFor(() => {
    expect(host.textContent).toContain('无法读取 Bot 列表');
    expect(host.textContent).toContain('近 24 小时成功4');
  });
  expect(
    request.mock.calls.filter(([config]) => config.url === '/bots/'),
  ).toHaveLength(2);
  expect(host.textContent).not.toContain('没有已同步用户名');
  expect(host.textContent).not.toContain('private failure');
  expect(host.textContent).not.toContain('无法读取 Bark 状态');
  expect(host.querySelector('[aria-label="选择机器人"]')).not.toBeNull();
});

it('Bot 列表为空时提示检查身份，秘书模式保留独立统计', async () => {
  request.mockImplementation(({ url }) => {
    if (url === '/private-notices/overview/') {
      return {
        data: {
          ...overview,
          bark_network_enabled: true,
          network_enabled: true,
        },
      };
    }
    return { data: { count: 0, next: null, previous: null, results: [] } };
  });
  const host = mountPage();
  await vi.waitFor(() => {
    expect(host.textContent).toContain('没有已同步用户名');
    expect(host.textContent).toContain('秘书模式 Bark 投递状态');
  });
  expect(
    request.mock.calls.filter(([config]) => config.url === '/bots/'),
  ).toHaveLength(1);
  expect(host.textContent).not.toContain('无法读取 Bot 列表');
});

it('复制 Bark 命令并隐藏原始接口错误', async () => {
  request.mockRejectedValue(new Error('private failure'));
  const writeText = vi.fn().mockResolvedValue(undefined);
  vi.stubGlobal('navigator', { clipboard: { writeText } });
  const host = mountPage();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('无法读取 Bark 状态'),
  );
  expect(host.textContent).not.toContain('private failure');
  expect(host.textContent).not.toContain('近 24 小时成功');
  const copy = [...host.querySelectorAll('button')].find((item) =>
    item.textContent?.includes('复制命令'),
  );
  copy?.click();
  await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith('/bark'));
});

it('读取多页启用 Bot，避免超过一页后静默截断', async () => {
  const firstPage = Array.from({ length: 100 }, (_, index) => ({
    ...bot,
    id: index + 1,
    name: `测试机器人 ${index + 1}`,
    username: `test_bot_${index + 1}`,
  }));
  const secondBot = {
    ...bot,
    id: 101,
    name: '第二测试机器人',
    username: 'second_bot',
  };
  request.mockImplementation((config) => {
    if (config.url === '/private-notices/overview/') {
      return { data: overview };
    }
    if (config.url === '/bots/') {
      const page = config.params?.page;
      return {
        data: {
          count: 101,
          next: page === 1 ? '/api/bots/?page=2' : null,
          previous: null,
          results: page === 1 ? firstPage : [secondBot],
        },
      };
    }
    throw new Error(`unexpected URL ${config.url}`);
  });
  const host = mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('第二测试机器人'));
  expect(
    host
      .querySelector('a[href="https://t.me/second_bot"]')
      ?.getAttribute('aria-label'),
  ).toContain('第二测试机器人');
  expect(
    request.mock.calls.filter(([config]) => config.url === '/bots/'),
  ).toHaveLength(2);
});
