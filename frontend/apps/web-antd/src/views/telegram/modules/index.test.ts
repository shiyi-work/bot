import type { ModuleState } from '#/api/modules';

import { createApp, nextTick } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { useAccessStore } from '@vben/stores';

import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import { createAccessMenus } from '#/router/access';
import { createRouterGuard } from '#/router/guard';
import { accessRoutes, routes } from '#/router/routes';
import { useAuthStore } from '#/store';

import ModulePage from './index.vue';

const request = vi.hoisted(() => vi.fn());
vi.mock(import('@vben/utils'), async (importOriginal) => ({
  ...(await importOriginal()),
  startProgress: vi.fn().mockResolvedValue(undefined),
  stopProgress: vi.fn().mockResolvedValue(undefined),
}));
vi.mock('#/api/request', () => ({
  requestClient: { instance: { request }, addResponseInterceptor: vi.fn() },
}));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));
vi.mock('#/layouts/basic.vue', () => ({ default: RouterView }));
vi.mock('#/layouts/auth.vue', () => ({ default: RouterView }));
vi.mock('#/views/_core/authentication/login.vue', () => ({
  default: RouterView,
}));
vi.mock('#/views/_core/fallback/forbidden.vue', () => ({
  default: { render: () => '无权访问' },
}));
vi.mock('#/views/telegram/lightsail/index.vue', () => ({
  default: { render: () => '光帆控制台' },
}));

const session = {
  authenticated: true,
  capabilities: ['dashboard.read', 'modules.manage', 'lightsail.manage'],
  csrf_token: 'csrf-test',
  disabled_modules: ['lightsail'],
  local_access: false,
  user: { id: '1', name: '测试管理', username: 'test' },
};
const tron: ModuleState = {
  description: '暂停扫块',
  effective: true,
  enabled: true,
  group: '监控',
  key: 'tron',
  label: 'TRON 地址监控',
  requires: [],
  version: 7,
};
const commerce = { ...tron, key: 'commerce', label: '商城与订单系统' };
const recharge = {
  ...tron,
  key: 'recharge',
  label: '充值管理',
  requires: ['commerce'],
};
const lightsail = {
  ...tron,
  key: 'lightsail',
  label: 'AWS 光帆',
  effective: false,
  enabled: false,
};
const response = (modules: ModuleState[]) => ({ data: { modules } });
const coreKeys = ['directory', 'buttons', 'settings', 'logs', 'releases'];
const polling = {
  ...tron,
  key: 'telegram',
  label: '机器人轮询与投递',
  switchable: true,
  state: 'enabled',
} as const;
const broadcasts = {
  ...tron,
  key: 'broadcasts',
  label: '消息群发',
  requires: ['telegram'],
};
const notices = { ...tron, key: 'private_notices', label: '私聊通知' };
const direct = {
  ...tron,
  key: 'private_messages',
  label: '单人私聊发送',
  requires: ['broadcasts', 'private_notices'],
};
const network = {
  active_recharges: 0,
  broadcast_ready: false,
  can_manage: true,
  services: [
    {
      key: 'telegram',
      label: 'Telegram Bot API',
      enabled: false,
      version: 14,
      source: 'database',
      state: 'waiting',
      detail: '等待轮询心跳',
      workers: ['run_bot', 'process_private_messages'],
    },
  ],
  pending_messages: 0,
  recharge_ready: false,
  workers: [],
};
let dispose: (() => void) | undefined;

function allowNetworks() {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({
        ...session,
        capabilities: [...session.capabilities, 'settings.manage'],
      }),
    ),
  );
}

beforeEach(() => {
  setActivePinia(createPinia());
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json(session)),
  );
});
afterEach(() => {
  dispose?.();
  dispose = undefined;
  document.body.replaceChildren();
  vi.unstubAllGlobals();
  request.mockReset();
});

function newRouter() {
  const router = createRouter({ history: createMemoryHistory(), routes });
  createRouterGuard(router);
  return router;
}

async function mountPage() {
  const router = newRouter();
  await router.push('/admin/modules');
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(ModulePage).use(router);
  app.mount(host);
  dispose = () => app.unmount();
  await vi.waitFor(() =>
    expect(request).toHaveBeenCalledWith(
      expect.objectContaining({ url: '/modules/' }),
    ),
  );
  await vi.waitFor(() =>
    expect(host.querySelector('.module-row, .ant-alert-error')).not.toBeNull(),
  );
  return { host, router };
}

function getButton(selector: string, root: ParentNode = document) {
  const button = root.querySelector<HTMLButtonElement>(selector);
  if (!button) throw new Error(`未找到按钮 ${selector}`);
  return button;
}

function switchFor(label: string) {
  return getButton(`button[aria-label="${label}"]`);
}

function moduleRow(label: string) {
  const row = switchFor(label).closest('section');
  if (!row) throw new Error(`未找到模块 ${label}`);
  return row;
}

it('从服务状态展示有待配置的冻结采集任务，不把扫块心跳当成采集成功', async () => {
  allowNetworks();
  const worker = {
    key: 'monitor_freeze_sources',
    label: '冻结预警采集',
    state: 'waiting',
    detail: '请先配置交易池节点或账号',
    heartbeat_at: null,
  };
  request.mockResolvedValueOnce(response([tron])).mockResolvedValueOnce({
    data: {
      ...network,
      services: [
        {
          ...network.services[0],
          key: 'tron',
          label: 'TRON 只读网络',
          state: 'running',
          detail: '扫块正常',
          workers: [worker.key],
        },
      ],
      workers: [worker],
    },
  });
  const { host } = await mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain(worker.detail));
  expect(host.textContent).toContain('冻结预警采集 · 等待就绪');
  expect(host.textContent).toContain('扫块正常');
});

it('业务模块管理不展示独立联网开关，状态查询不触发配置写入', async () => {
  allowNetworks();
  request
    .mockResolvedValueOnce(response([polling]))
    .mockResolvedValueOnce({ data: network });
  const { host } = await mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('等待轮询心跳'));
  expect(host.querySelector('[aria-label="账号登录与会话检查"]')).toBeNull();
  expect(host.textContent).not.toContain('网络调用');
  expect(request.mock.calls.map(([call]) => call.url)).toEqual([
    '/modules/',
    '/runtime-status/',
  ]);
});

it('五项旧开关只有常驻和历史记录，轮询与投递独立于机器人管理，业务模块关闭后仍保留开关', async () => {
  const core: ModuleState[] = coreKeys.map((key) => ({
    ...tron,
    key,
    label: key,
    switchable: false,
    state: 'core',
    legacy_enabled: false,
  }));
  request.mockResolvedValueOnce(response([...core, polling, lightsail]));
  const { host } = await mountPage();
  await vi.waitFor(() =>
    expect(host.querySelectorAll('[role="switch"]')).toHaveLength(2),
  );
  expect(host.querySelectorAll('.module-label .ant-tag')).toHaveLength(7);
  expect(host.textContent?.match(/常驻/gu)).toHaveLength(5);
  expect(host.textContent).toContain('旧开关记录为关闭');
  expect(host.textContent).toContain('版本 7');
  expect(switchFor(lightsail.label).getAttribute('aria-checked')).toBe('false');
  expect(switchFor(polling.label).getAttribute('aria-checked')).toBe('true');
  expect(host.textContent).toContain('机器人编辑、启动和停止始终保留');
  expect(request).toHaveBeenCalledOnce();
});

it('旧开关全部关闭后保留有权访问的常驻路由和群发撤销入口，其他可选页面仍被拒绝', async () => {
  const router = newRouter();
  const capabilities = [
    'bots.read',
    'buttons.read',
    'directory.read',
    'modules.manage',
    'settings.manage',
    'logs.read',
    'deployment.manage',
    'tron.read',
    'broadcasts.manage',
    'accounts.manage',
    'lightsail.manage',
    'commerce.orders',
  ];
  const disabled = [
    'telegram',
    'accounts',
    'dashboard',
    'broadcasts',
    'private_notices',
    'bark',
    'tron',
    'commerce',
    'lightsail',
    ...coreKeys,
  ];
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({ ...session, capabilities, disabled_modules: disabled }),
    ),
  );
  const paths = [
    'telegram-bots',
    'telegram-buttons',
    'broadcasts',
    'telegram-users',
    'telegram-groups',
    'telegram-group-members',
    'modules',
    'settings',
    'logs',
    'releases',
  ];
  // 只替换本用例中不挂载的页面，保留真实的路由匹配、守卫和菜单。
  const pagePaths = new Set(paths.map((path) => `/admin/${path}`));
  for (const record of router.getRoutes()) {
    if (pagePaths.has(record.path) && record.components?.default) {
      record.components = { ...record.components, default: RouterView };
    }
  }
  for (const path of paths) {
    await router.push(`/admin/${path}`);
    expect(router.currentRoute.value.fullPath).toBe(`/admin/${path}`);
  }
  const menus = useAccessStore().accessMenus.flatMap((menu) =>
    menu.children?.length
      ? menu.children.map((child) => child.path)
      : [menu.path],
  );
  expect(menus.toSorted()).toEqual([...pagePaths].toSorted());
  expect(useAuthStore().moduleEnabled('broadcasts')).toBe(false);
  for (const path of [
    'telegram-accounts',
    'private-notices',
    'bark',
    'tron-addresses',
    'commerce/users',
    'lightsail',
  ]) {
    await router.push(`/admin/${path}`);
    expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json({ ...session, capabilities: [] })),
  );
  await useAuthStore().refreshSession();
  for (const path of paths) {
    await router.push(`/admin/${path}`);
    expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
  }
  expect(useAccessStore().accessMenus).toHaveLength(0);
});

it('另一个窗口变更开关后，丢弃尚未提交的旧确认，重新核对开关和版本', async () => {
  const closed = { ...tron, effective: false, enabled: false, version: 8 };
  request
    .mockResolvedValueOnce(response([tron]))
    .mockResolvedValueOnce(response([closed]));
  const { host } = await mountPage();
  switchFor(tron.label).click();
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '确认关闭',
    ),
  );
  useAuthStore().resumeRevision++;
  await vi.waitFor(() => expect(host.textContent).toContain('版本 8'));
  expect(switchFor(tron.label).getAttribute('aria-checked')).toBe('false');
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal-footer')).toBeNull(),
  );
  expect(request).toHaveBeenCalledTimes(2);
  expect(request).not.toHaveBeenCalledWith(
    expect.objectContaining({ method: 'PATCH' }),
  );
});

it('保存轮询模块后单独核对任务心跳，不能把模块条件满足写成已运行', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({
        ...session,
        capabilities: [...session.capabilities, 'settings.manage', 'bots.read'],
      }),
    ),
  );
  const disabled = {
    ...polling,
    effective: false,
    enabled: false,
    state: 'disabled',
    version: 6,
  } as const;
  request
    .mockResolvedValueOnce(response([disabled]))
    .mockResolvedValueOnce({ data: network })
    .mockResolvedValueOnce(response([polling]))
    .mockResolvedValueOnce({ data: network });
  const { host } = await mountPage();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('请先核对业务模块及依赖'),
  );
  expect(host.querySelector('a[href="/admin/telegram-bots"]')).not.toBeNull();
  switchFor(polling.label).click();
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '单发与群发待发合计 0 条',
    ),
  );
  expect(request).toHaveBeenCalledTimes(2);
  getButton('.ant-modal-footer button:last-child').click();
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(4));
  await vi.waitFor(() => expect(host.textContent).toContain('模块条件已满足'));
  expect(host.textContent).toContain('等待轮询心跳');
  expect(host.textContent).not.toContain('版本 14');
  expect(host.textContent).toContain('版本 7');
  expect(host.textContent).not.toContain('运行中');
  expect(document.querySelector('.ant-message-success')).toBeNull();
  expect(
    host.querySelector('.module-runtime a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
  expect(request).toHaveBeenLastCalledWith(
    expect.objectContaining({ url: '/runtime-status/' }),
  );
});

it('暂停轮询前列出间接影响，单发等待群发时指向真正关闭的轮询开关', async () => {
  request
    .mockResolvedValueOnce(response([polling, broadcasts, notices, direct]))
    .mockResolvedValueOnce(
      response([
        {
          ...polling,
          effective: false,
          enabled: false,
          state: 'disabled',
          version: 8,
        },
        { ...broadcasts, effective: false },
        notices,
        { ...direct, effective: false },
      ]),
    );
  await mountPage();
  switchFor(polling.label).click();
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '同时暂停消息群发、单人私聊发送',
    ),
  );
  getButton('.ant-modal-footer button:last-child').click();
  const entry = moduleRow(direct.label);
  await vi.waitFor(() =>
    expect(entry.textContent).toContain('请在本页开启「机器人轮询与投递」'),
  );
  expect(entry.textContent).toContain('配置开启');
  expect(useAuthStore().moduleEnabled('private_messages')).toBe(false);
  expect(useAuthStore().moduleEnabled('private_notices')).toBe(true);
});

it('旧目录暂停单发时保留独立开关，重开需明确核对待发影响，取消不提交', async () => {
  const legacy = {
    ...direct,
    enabled: false,
    effective: false,
    version: 0,
    blocking_reason: {
      code: 'legacy_directory_disabled',
      message: '旧用户目录开关曾暂停单发。',
    },
  };
  request.mockResolvedValueOnce(
    response([polling, broadcasts, notices, legacy]),
  );
  const { host } = await mountPage();
  expect(host.textContent).toContain('legacy_directory_disabled');
  expect(useAuthStore().moduleEnabled('broadcasts')).toBe(true);
  switchFor(direct.label).click();
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '当前无法确认待发数量',
    ),
  );
  expect(document.querySelector('.ant-modal')?.textContent).toContain(
    '启用后可能立即投递积压消息',
  );
  expect(document.querySelector('.ant-modal')?.textContent).toContain(
    '停止投递并防止监督器自动重启',
  );
  getButton('.ant-modal-footer button:first-child').click();
  await vi.waitFor(() => expect(switchFor(direct.label).disabled).toBe(false));
  expect(request).toHaveBeenCalledOnce();
  expect(useAuthStore().moduleEnabled('private_messages')).toBe(false);
});

it('心跳失效、网络接口异常和撤销权限分别展示，无权限不读取网络状态', async () => {
  allowNetworks();
  request
    .mockResolvedValueOnce(response([polling]))
    .mockResolvedValueOnce({
      data: {
        ...network,
        services: [
          {
            ...network.services[0],
            enabled: true,
            state: 'waiting',
            detail: '等待任务',
          },
        ],
        workers: [
          {
            key: 'run_bot',
            label: '机器人轮询',
            state: 'stale',
            detail: '等待当前版本的心跳',
          },
        ],
      },
    })
    .mockResolvedValueOnce(response([polling]))
    .mockRejectedValueOnce(new Error('私有服务错误'));
  const { host } = await mountPage();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('等待当前版本的心跳'),
  );
  expect(host.textContent).toContain('心跳失效');
  getButton('.management-toolbar button.ant-btn', host).click();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('无法确认运行状态'),
  );
  expect(host.textContent).not.toContain('私有服务错误');
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json(session)),
  );
  await useAuthStore().refreshSession();
  await nextTick();
  expect(host.querySelector('.module-runtime')).toBeNull();
  expect(
    host.querySelector('a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
  expect(host.textContent).toContain('无运行设置权限');
  expect(request).toHaveBeenCalledTimes(4);
});

it('刷新失败不再用旧配置宣称条件满足或继续混用新心跳，重读后恢复开关', async () => {
  allowNetworks();
  request
    .mockResolvedValueOnce(response([polling]))
    .mockResolvedValueOnce({ data: network })
    .mockRejectedValueOnce(new Error('连接异常'))
    .mockResolvedValueOnce(response([polling]))
    .mockResolvedValueOnce({ data: network });
  const { host } = await mountPage();
  const reload = getButton('.management-toolbar button.ant-btn', host);
  await vi.waitFor(() => expect(host.textContent).toContain('等待轮询心跳'));
  reload.click();
  await vi.waitFor(() => expect(host.textContent).toContain('当前状态未知'));
  expect(host.textContent).toContain('仅显示上次读取的配置');
  expect(host.textContent).not.toContain('模块条件已满足');
  expect(host.querySelector('.module-runtime')).toBeNull();
  expect(switchFor(polling.label).disabled).toBe(true);
  expect(request).toHaveBeenCalledTimes(3);
  reload.click();
  await vi.waitFor(() => expect(host.textContent).toContain('等待轮询心跳'));
  expect(host.textContent).toContain('模块条件已满足');
  expect(switchFor(polling.label).disabled).toBe(false);
  expect(request).toHaveBeenCalledTimes(5);
});

it.each([
  'disabled',
  'missing',
  'stale',
  'duplicate',
  'untimed',
  'running',
] as const)(
  '群发模块结合共享网络、独立开关和任务心跳判断就绪状态（%s）',
  async (condition) => {
    allowNetworks();
    const enabled = condition !== 'disabled';
    const task = {
      key: 'process_private_messages',
      label: '投递任务',
      state: condition === 'stale' ? 'stale' : 'running',
      heartbeat_at: condition === 'untimed' ? null : '2026-12-23T01:02:03Z',
      detail: '工作进程心跳',
    };
    const tasks = condition === 'missing' ? [] : [task];
    if (condition === 'duplicate') tasks.push(task);
    request
      .mockResolvedValueOnce(
        response([polling, { ...broadcasts, enabled, effective: enabled }]),
      )
      .mockResolvedValueOnce({
        data: {
          ...network,
          broadcast_ready: enabled,
          services: [
            {
              ...network.services[0],
              enabled: true,
              state: 'running',
              detail: '共享轮询运行中',
            },
          ],
          workers: [{ ...task, key: 'run_bot', label: '机器人轮询' }, ...tasks],
        },
      });
    await mountPage();
    const entry = moduleRow(broadcasts.label);
    await vi.waitFor(() =>
      expect(entry.textContent).toContain('Telegram Bot API'),
    );
    if (condition === 'running') {
      expect(entry.textContent).toContain('消息投递已就绪');
      expect(entry.querySelector('time')?.dateTime).toBe(task.heartbeat_at);
    } else {
      expect(entry.textContent).not.toContain('消息投递已就绪');
      expect(entry.textContent).not.toContain('运行中');
      expect(entry.textContent).toContain(
        enabled ? '汇总状态与任务心跳不一致' : '请先核对业务模块及依赖',
      );
    }
  },
);

it.each([
  'paused',
  'old-server',
  'missing',
  'no-poll',
  'invalid-marker',
  'old-beat',
  'resumed',
] as const)('机器人独立轮询与投递心跳分开核对（%s）', async (mode) => {
  allowNetworks();
  const running = {
    key: 'run_bot',
    label: '机器人轮询',
    state: 'running',
    heartbeat_at: '2026-12-23T01:02:03Z',
    detail: '已成功轮询',
  };
  const stopped = { required: false, state: 'stopped', heartbeat_at: null };
  const delivery = {
    ...running,
    ...(mode === 'resumed' ? {} : stopped),
    ...(mode === 'old-server' ? { required: undefined } : {}),
    ...(mode === 'invalid-marker' ? { required: 'false' } : {}),
    ...(mode === 'old-beat' ? { heartbeat_at: running.heartbeat_at } : {}),
    label: '私聊任务',
    key: 'process_private_messages',
    detail: mode === 'resumed' ? '已恢复投递' : '私聊队列已关闭',
  };
  request.mockResolvedValueOnce(response([polling])).mockResolvedValueOnce({
    data: {
      ...network,
      services: [
        {
          ...network.services[0],
          enabled: true,
          state: 'running',
          detail: '轮询正常',
        },
      ],
      workers: [
        mode === 'no-poll' ? { ...running, ...stopped } : running,
        ...(mode === 'missing' ? [] : [delivery]),
      ],
    },
  });
  await mountPage();
  const entry = moduleRow(polling.label);
  await vi.waitFor(() =>
    expect(entry.textContent).toContain('Telegram Bot API'),
  );
  if (mode === 'paused' || mode === 'resumed') {
    expect(entry.textContent).toContain('轮询正常');
    expect(entry.textContent).not.toContain('status_unknown');
    expect(entry.textContent).toContain(delivery.detail);
  } else {
    expect(entry.textContent).toContain('status_unknown');
    expect(entry.textContent).not.toContain('轮询正常');
  }
});

it('保存中撤销模块管理权限，迟到回执不得覆盖新身份菜单和状态', async () => {
  let finish!: () => void;
  request.mockResolvedValueOnce(response([lightsail])).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = () =>
          resolve(
            response([
              { ...lightsail, enabled: true, effective: true, version: 8 },
            ]),
          );
      }),
  );
  const { host } = await mountPage();
  switchFor(lightsail.label).click();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({
        ...session,
        capabilities: ['dashboard.read', 'lightsail.manage'],
      }),
    ),
  );
  await useAuthStore().refreshSession();
  finish();
  await nextTick();
  await vi.waitFor(() => expect(host.textContent).toContain('无模块管理权限'));
  expect(useAuthStore().moduleEnabled('lightsail')).toBe(false);
  expect(host.querySelector('[role="switch"]')).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
});

it.each([
  ['重复模块', [polling, polling]],
  ['缺少依赖', [recharge]],
  [
    '依赖关闭仍称有效',
    [{ ...commerce, enabled: false, effective: false }, recharge],
  ],
  ['常驻键伪装为可切换', [{ ...polling, key: 'settings' }]],
] as const)('读取%s时不显示可操作开关，不覆盖会话', async (_, rows) => {
  request.mockResolvedValueOnce(response([...rows]));
  const { host } = await mountPage();
  expect(host.textContent).toContain('读取模块失败');
  expect(host.querySelector('[role="switch"]')).toBeNull();
  expect(useAuthStore().moduleEnabled('lightsail')).toBe(false);
});

async function mountOverview(capabilities: readonly string[]) {
  const { default: Overview } = await import('../overview/index.vue');
  const router = newRouter();
  const disabled = ['telegram', 'directory', 'settings', 'tron', 'accounts'];
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({
        ...session,
        capabilities: ['dashboard.read', ...capabilities],
        disabled_modules: disabled,
      }),
    ),
  );
  await router.push('/admin/overview');
  request.mockResolvedValueOnce({
    data: {
      generated_at: '2026-12-23T00:00:00Z',
      telegram_bots: 3,
      telegram_groups: 2,
      telegram_users: 4,
      bot_enabled: true,
      active_tron_addresses: 0,
      tron_errors: 0,
      total_balance_sun: 0,
      tron_monitor_enabled: true,
    },
  });
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(Overview).use(router);
  app.mount(host);
  dispose = () => app.unmount();
  await vi.waitFor(() => expect(host.textContent).toContain('配置已开启'));
  return host;
}

it.each([
  ['有两项权限', ['settings.manage', 'modules.manage'], true, true],
  ['仅允许运行设置', ['settings.manage'], false, true],
  ['仅允许模块管理', ['modules.manage'], false, false],
  ['没有两项权限', [], false, false],
] as const)(
  '总览在%s时分别显示进程状态指引和运行设置入口',
  async (_, capabilities, showRuntime, showSettings) => {
    const host = await mountOverview(capabilities);
    const runtime = host.querySelector('a[href="/admin/modules"]');
    const settings = host.querySelector('a[href="/admin/settings"]');
    if (showRuntime) {
      expect(runtime?.textContent).toContain('查看进程状态');
      expect(host.textContent).not.toContain('请联系管理员');
    } else {
      expect(runtime).toBeNull();
      expect(host.textContent).not.toContain('模块管理');
      expect(host.textContent).toContain('请联系管理员核对进程状态');
    }
    if (showSettings) {
      expect(settings?.textContent).toContain('打开运行设置');
    } else {
      expect(settings).toBeNull();
    }
  },
);

it('总览隐藏关闭的 TRON 和账号入口，同时保留机器人、目录、运行设置入口', async () => {
  const host = await mountOverview([
    'modules.manage',
    'bots.read',
    'directory.read',
    'settings.manage',
    'tron.read',
    'accounts.manage',
  ]);
  for (const path of [
    'telegram-bots',
    'telegram-users',
    'telegram-groups',
    'settings',
  ]) {
    expect(host.querySelector(`a[href="/admin/${path}"]`)).not.toBeNull();
  }
  expect(host.textContent).not.toContain('TRON');
  expect(host.textContent).not.toContain('管理 Telegram 账号');
  useAuthStore().setDisabledModules(['telegram', 'directory', 'settings']);
  await nextTick();
  expect(host.textContent).toContain('TRON 地址监控');
  expect(host.textContent).toContain('TRON 定时监控');
  expect(host.textContent).toContain('管理 Telegram 账号');
});

it('菜单、直达和刷新共用模块限制，关闭总览后仍有可达首页', async () => {
  const router = newRouter();
  await router.push('/admin/lightsail');
  expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
  const auth = useAuthStore();
  auth.setDisabledModules(['dashboard', 'lightsail']);
  await router.push('/admin/overview');
  expect(router.currentRoute.value.name).toBe('ModuleManagement');
  expect(useAccessStore().accessMenus.map((m) => m.path)).toEqual([
    '/admin/modules',
  ]);
  const commerceMenu = (capabilities: string[], disabled: string[]) =>
    createAccessMenus(accessRoutes, router, capabilities, disabled).flatMap(
      (m) => m.children?.map((c) => c.path) ?? [],
    );
  expect(commerceMenu(['commerce.recharges'], ['recharge'])).toEqual([]);
  expect(
    commerceMenu(['commerce.recharges', 'commerce.orders.read'], ['recharge']),
  ).toEqual(['/admin/commerce/center', '/admin/commerce/orders']);
  expect(commerceMenu(['commerce.orders.read'], ['commerce'])).toEqual([]);
  expect(
    createAccessMenus(
      accessRoutes,
      router,
      ['settings.manage'],
      ['settings'],
    )[0]?.children?.map((c) => c.path),
  ).toEqual(['/admin/private-notices', '/admin/bark']);
});

it('启用光帆仅发送一次带版本的写入并同步菜单和路由', async () => {
  request.mockResolvedValueOnce(response([lightsail]));
  let finish!: () => void;
  request.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = () =>
          resolve(
            response([
              { ...lightsail, enabled: true, effective: true, version: 8 },
            ]),
          );
      }),
  );
  const { router } = await mountPage();
  const button = switchFor(lightsail.label);
  button.click();
  button.click();
  expect(request).toHaveBeenCalledTimes(2);
  expect(request).toHaveBeenLastCalledWith(
    expect.objectContaining({
      url: '/modules/lightsail/',
      method: 'PATCH',
      data: { enabled: true, version: 7 },
    }),
  );
  finish();
  await vi.waitFor(() =>
    expect(
      useAccessStore().accessMenus.some((m) => m.path === '/admin/lightsail'),
    ).toBe(true),
  );
  await router.push('/admin/lightsail');
  expect(router.currentRoute.value.name).toBe('Lightsail');
});

it.each([
  ['缺失目标', []],
  ['版本未更新', [{ ...lightsail, enabled: true, effective: true }]],
  ['保存值不一致', [{ ...lightsail, version: 8 }]],
  ['版本跳跃', [{ ...lightsail, enabled: true, effective: true, version: 9 }]],
] as const)(
  '保存响应%s时要求重新核对，不提示成功或放行路由',
  async (_, result) => {
    request
      .mockResolvedValueOnce(response([lightsail]))
      .mockResolvedValueOnce(response([...result]));
    const { host, router } = await mountPage();
    switchFor(lightsail.label).click();
    await vi.waitFor(() =>
      expect(host.textContent).toContain('无法确认保存结果'),
    );
    expect(switchFor(lightsail.label).disabled).toBe(true);
    expect(useAuthStore().moduleEnabled('lightsail')).toBe(false);
    expect(document.querySelector('.ant-message-success')).toBeNull();
    await router.push('/admin/lightsail');
    expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
    expect(request).toHaveBeenCalledTimes(2);
  },
);

it('关闭商城前提示受影响模块，恢复后保留子模块开关和版本', async () => {
  request
    .mockResolvedValueOnce(response([commerce, recharge]))
    .mockResolvedValueOnce(
      response([
        {
          ...commerce,
          enabled: false,
          effective: false,
          version: 8,
          state: 'disabled',
          blocking_reason: {
            code: 'operator_disabled',
            message: '操作者已关闭此模块。',
          },
        },
        {
          ...recharge,
          effective: false,
          state: 'waiting_dependency',
          blocking_reason: {
            code: 'dependency_disabled',
            message: '等待依赖模块开启。',
            requires: ['commerce'],
          },
        },
      ]),
    )
    .mockResolvedValueOnce(response([{ ...commerce, version: 9 }, recharge]));
  const { host } = await mountPage();
  expect(host.textContent).toContain('业务模块');
  expect(host.textContent).not.toContain('个已生效');
  expect(
    host.querySelector('a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
  expect(host.textContent).toContain('无运行设置权限');
  switchFor(commerce.label).click();
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '同时暂停充值管理',
    ),
  );
  expect(document.querySelector('.ant-modal')?.textContent).toContain('漏单');
  expect(request).toHaveBeenCalledTimes(1);
  getButton('.ant-modal-footer button:last-child').click();
  await vi.waitFor(() => expect(host.textContent).toContain('等待依赖'));
  expect(switchFor(recharge.label).getAttribute('aria-checked')).toBe('true');
  expect(useAuthStore().moduleEnabled('recharge')).toBe(false);
  expect(host.textContent).toContain('dependency_disabled');
  expect(host.textContent).toContain('请在本页开启「商城与订单系统」');
  expect(document.body.textContent).not.toContain('undefined');
  await vi.waitFor(() =>
    expect(switchFor(commerce.label).disabled).toBe(false),
  );
  switchFor(commerce.label).click();
  await vi.waitFor(() =>
    expect(useAuthStore().moduleEnabled('recharge')).toBe(true),
  );
  expect(host.textContent).toContain('版本 9');
  expect(switchFor(recharge.label).closest('section')?.textContent).toContain(
    '版本 7',
  );
  expect(request).toHaveBeenLastCalledWith(
    expect.objectContaining({
      url: '/modules/commerce/',
      data: { enabled: true, version: 8 },
    }),
  );
  expect(request).toHaveBeenCalledTimes(3);
});

it('空列表支持刷新，版本冲突时阻止直接重试并保留原开关', async () => {
  request
    .mockResolvedValueOnce(response([]))
    .mockResolvedValueOnce(response([lightsail]))
    .mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: {} },
    });
  const { host } = await mountPage();
  await vi.waitFor(() => expect(host.textContent).toContain('读取模块失败'));
  expect(useAuthStore().moduleEnabled('lightsail')).toBe(false);
  getButton('.management-toolbar button.ant-btn', host).click();
  await vi.waitFor(() => expect(host.textContent).toContain(lightsail.label));
  switchFor(lightsail.label).click();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('已被其他管理员修改'),
  );
  expect(switchFor(lightsail.label).getAttribute('aria-checked')).toBe('false');
  expect(switchFor(lightsail.label).disabled).toBe(true);
});

it('本地调试可以主动登录员工管理员，未切换身份前无法打开光帆', async () => {
  const router = newRouter();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({
        ...session,
        authenticated: false,
        user: null,
        local_access: true,
        disabled_modules: [],
        capabilities: ['modules.manage'],
      }),
    ),
  );
  await router.push('/admin/lightsail');
  expect(router.currentRoute.value.name).toBe('BackofficeForbidden');
  await router.push({
    path: LOGIN_PATH,
    query: { redirect: '/admin/lightsail' },
  });
  expect(router.currentRoute.value.name).toBe('Login');
});

it('过期会话响应仍可撤销角色，不能用过期模块状态覆盖较新的保存结果', async () => {
  const auth = useAuthStore();
  await auth.refreshSession();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({ ...session, capabilities: ['dashboard.read'] }),
    ),
  );
  const refreshing = auth.refreshSession();
  auth.setDisabledModules(['broadcasts']);
  await refreshing;
  expect(auth.moduleEnabled('broadcasts')).toBe(false);
  expect(auth.can('lightsail.manage')).toBe(false);
  expect(auth.can('modules.manage')).toBe(false);
});

it('账号页忽略旧运行设置开关，撤销权限后隐藏配置链接', async () => {
  const { default: Accounts } = await import('../accounts/index.vue');
  const auth = useAuthStore();
  const router = newRouter();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({
        ...session,
        capabilities: ['accounts.manage', 'settings.manage'],
      }),
    ),
  );
  await router.push('/admin/telegram-accounts');
  request.mockResolvedValue({ data: { count: 0, results: [] } });
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(Accounts).use(router);
  app.mount(host);
  dispose = () => app.unmount();
  expect(host.querySelector('.account-settings-link')).not.toBeNull();
  auth.setDisabledModules(['settings']);
  await nextTick();
  expect(host.querySelector('.account-settings-link')).not.toBeNull();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () =>
      Response.json({ ...session, capabilities: ['accounts.manage'] }),
    ),
  );
  await auth.refreshSession();
  await nextTick();
  expect(host.querySelector('.account-settings-link')).toBeNull();
});
