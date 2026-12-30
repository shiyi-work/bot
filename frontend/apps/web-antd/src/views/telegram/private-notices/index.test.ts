import type { PrivateNoticeOverview } from '#/api/private-notices';

import { createApp, nextTick } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { afterEach, expect, it, vi } from 'vitest';

import { createAccessMenus } from '#/router/access';
import { accessRoutes, routes } from '#/router/routes';

import PrivateNotices from './index.vue';

const request = vi.hoisted(() => vi.fn());
const auth = vi.hoisted(() => ({
  can: vi.fn<(capability: string) => boolean>(() => true),
  moduleEnabled: vi.fn<(key: string) => boolean>(() => true),
}));
vi.mock('#/layouts/basic.vue', () => ({ default: RouterView }));
vi.mock('#/store', () => ({ useAuthStore: () => auth }));
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));

const overview: PrivateNoticeOverview = {
  bark_network_enabled: true,
  bark_worker_enabled: true,
  channels: [
    { channel: 'bark', enabled: 8, failed_24h: 2, pending: 1, sent_24h: 32 },
    { channel: 'pushplus', enabled: 0, failed_24h: 0, pending: 0, sent_24h: 0 },
    { channel: 'email', enabled: 6, failed_24h: 0, pending: 3, sent_24h: 10 },
    { channel: 'webhook', enabled: 3, failed_24h: 0, pending: 0, sent_24h: 9 },
  ],
  connections: 17,
  last_delivery_at: '2026-12-14T14:44:08+08:00',
  network_enabled: true,
  subscribers: 11,
};

let unmount: (() => void) | undefined;
async function mountPage() {
  const host = document.createElement('div');
  document.body.append(host);
  const router = createRouter({ history: createMemoryHistory(), routes });
  // 先完成目标页导航，避免安装路由时从默认首页异步加载无关的兜底页面。
  await router.push('/admin/private-notices');
  expect(router.currentRoute.value.name).toBe('TelegramPrivateNotices');
  const app = createApp(PrivateNotices).use(router);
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
});

it('只给运行设置管理员显示私聊通知，刷新直达地址沿用同一权限', () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  const path = '/admin/private-notices';
  function menusFor(capabilities: string[]) {
    return createAccessMenus(accessRoutes, router, capabilities)
      .find((item) => item.path === '/admin')
      ?.children?.map((item) => item.path);
  }
  expect(menusFor(['bots.read', 'directory.read'])).not.toContain(path);
  expect(menusFor(['settings.manage'])).toContain(path);
  expect(menusFor(['settings.manage'])).toContain('/admin/bark');
  expect(router.resolve(path)).toMatchObject({
    meta: { authority: ['settings.manage'], title: '私聊通知' },
    name: 'TelegramPrivateNotices',
  });
  expect(router.resolve('/admin/bark')).toMatchObject({
    meta: {
      authority: ['settings.manage'],
      moduleKey: 'bark',
      title: 'Bark 通知',
    },
    name: 'TelegramBark',
  });
});

async function openStats(host: HTMLElement) {
  const details = host.querySelector('details');
  if (!details) throw new Error('秘书模式统计入口不可用');
  details.open = true;
  details.dispatchEvent(new Event('toggle'));
  await nextTick();
}

it.each(['broadcasts.manage', 'directory.read', 'bots.read'])(
  '缺少 %s 权限时只可查看原有统计，不发起收件人请求',
  async (disabled) => {
    auth.can.mockImplementation((key) => key !== disabled);
    request.mockResolvedValueOnce({ data: overview });
    const host = await mountPage();
    expect(host.querySelector('.ant-select')).toBeNull();
    expect(host.textContent).toContain('没有通过机器人发送私聊消息的权限');
    expect(request).not.toHaveBeenCalled();
    await openStats(host);
    await vi.waitFor(() => expect(host.textContent).toContain('PushPlus'));
    expect(request).toHaveBeenCalledOnce();
  },
);

it('单人私聊发送已独立启用时，旧目录开关不再限制发送入口', async () => {
  auth.moduleEnabled.mockImplementation((name) => name !== 'directory');
  const host = await mountPage();
  expect(host.querySelector('.ant-select')).not.toBeNull();
  expect(host.textContent).toContain('设置通知参数');
});

it.each(['telegram', 'broadcasts', 'private_notices', 'private_messages'])(
  '停用 %s 模块时隐藏发送控件',
  async (disabled) => {
    auth.moduleEnabled.mockImplementation((key) => key !== disabled);
    const host = await mountPage();
    expect(host.querySelector('.ant-select')).toBeNull();
    expect(host.textContent).toContain('模块管理');
    if (disabled === 'private_messages')
      expect(host.textContent).toContain('先核对待发消息');
    expect(Boolean(host.querySelector('details'))).toBe(
      disabled !== 'private_notices',
    );
    expect(request).not.toHaveBeenCalled();
  },
);

it.each(['settings.manage', 'bark'])(
  '缺少 %s 时隐藏 Bark 入口',
  async (disabled) => {
    auth.can.mockImplementation((key) => key !== disabled);
    auth.moduleEnabled.mockImplementation((key) => key !== disabled);
    const host = await mountPage();
    expect(host.querySelector('a[href="/admin/bark"]')).toBeNull();
    expect(host.querySelector('a[href="/admin/telegram-users"]')).toBeNull();
    expect(request).not.toHaveBeenCalled();
  },
);

it('按渠道显示聚合结果，加载期间忽略重复刷新', async () => {
  let resolve!: (result: { data: PrivateNoticeOverview }) => void;
  request.mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  const host = await mountPage();
  expect(host.querySelector('a[href="/admin/telegram-users"]')).toBeNull();
  expect(host.querySelector('a[href="/admin/bark"]')?.textContent).toContain(
    '前往 Bark 通知',
  );
  expect(host.textContent).toContain('设置通知参数和私聊推送内容');
  expect(host.textContent).toContain('/bark');
  expect(host.querySelector('details')?.open).toBe(false);
  expect(request).not.toHaveBeenCalled();
  await openStats(host);
  expect(host.textContent).toContain('正在读取投递统计');
  const refresh = host.querySelector<HTMLButtonElement>('details button');
  expect(refresh).toBeTruthy();
  refresh?.click();
  expect(request).toHaveBeenCalledOnce();
  expect(request).toHaveBeenCalledWith({
    pageHandlesError: true,
    responseReturn: 'raw',
    signal: expect.any(AbortSignal),
    url: '/private-notices/overview/',
  });
  resolve({ data: overview });
  await vi.waitFor(() => expect(host.textContent).toContain('PushPlus'));
  expect(
    [...host.querySelectorAll('dd')]
      .map((field) => field.textContent?.trim())
      .slice(0, 2),
  ).toEqual(['17', '11']);
  expect(host.textContent).not.toContain('第三方网络开关');
  expect(host.querySelector('time')?.dateTime).toBe(overview.last_delivery_at);
  expect(
    [...host.querySelectorAll('tbody tr[data-row-key="bark"] td')].map((cell) =>
      cell.textContent?.trim(),
    ),
  ).toEqual(['Bark', '8', '1', '32', '2']);
  expect(host.textContent).toContain('邮件');
  expect(host.textContent).toContain('Webhook');
  expect(
    host.querySelector('details a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
  expect(host.textContent).not.toContain('ENABLE_');
});

it('统计读取失败时可恢复，空记录有明确提示且不展示旧网络开关', async () => {
  request
    .mockRejectedValueOnce(new Error('不应展示原始错误'))
    .mockResolvedValueOnce({
      data: {
        bark_network_enabled: false,
        bark_worker_enabled: false,
        channels: [],
        connections: 0,
        last_delivery_at: null,
        network_enabled: false,
        subscribers: 0,
      },
    });
  const host = await mountPage();
  await openStats(host);
  await vi.waitFor(() =>
    expect(host.textContent).toContain('无法加载私聊通知统计'),
  );
  expect(host.textContent).not.toContain('不应展示原始错误');
  expect(host.textContent).not.toContain('暂无渠道统计');
  host.querySelector<HTMLButtonElement>('details button')?.click();
  await vi.waitFor(() => expect(host.textContent).toContain('暂无渠道统计'));
  expect(host.textContent).toContain('暂无成功记录');
  expect(host.textContent).not.toContain('第三方网络开关');
  expect(host.textContent).toContain('/notify');
  expect(host.textContent).toContain('/notifications');
  expect(host.textContent).not.toContain('无法加载私聊通知统计');
  expect(request).toHaveBeenCalledTimes(2);
});
