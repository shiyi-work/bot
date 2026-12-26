import type {
  TelegramGroup,
  TelegramGroupMember,
  TelegramUser,
} from '#/api/telegram-directory';

import { createApp, h, nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter, RouterView } from 'vue-router';

import { afterEach, assert, beforeEach, expect, it, vi } from 'vitest';

import CommerceUsers from './commerce/users.vue';
import GroupMembers from './group-members/index.vue';
import Groups from './groups/index.vue';
import Users from './users/index.vue';

const api = vi.hoisted(() => ({
  getDirectoryBotApi: vi.fn(),
  getDirectoryBotsApi: vi.fn(),
  getTelegramGroupApi: vi.fn(),
  getTelegramGroupMembersApi: vi.fn(),
  getTelegramGroupsApi: vi.fn(),
  getTelegramUsersApi: vi.fn(),
}));
const can = vi.hoisted(() => vi.fn<(capability: string) => boolean>());
const moduleEnabled = vi.hoisted(() => vi.fn((_key: string) => true));

vi.mock('#/api/telegram-directory', () => api);
vi.mock('#/store', () => ({
  useAuthStore: () => ({ can, moduleEnabled, session: { user: { id: '8' } } }),
}));

const largeUserId = '9007199254740993';
const largeGroupId = '-9007199254740993';
const membersPath = '/admin/telegram-group-members';
const bot = { id: 101, name: '主要机器人' };
const otherBot = { id: 202, name: '另一机器人' };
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
const group: TelegramGroup = {
  bot: bot.id,
  bot_name: bot.name,
  first_seen_at: null,
  group_type: 'supergroup',
  id: 301,
  is_active: true,
  last_seen_at: null,
  member_count: 1,
  message_count: 1,
  telegram_id: largeGroupId,
  title: '',
  username: '',
};

beforeEach(() => {
  can.mockReturnValue(true);
  moduleEnabled.mockReturnValue(true);
  api.getDirectoryBotsApi.mockResolvedValue(page([bot, otherBot]));
  api.getDirectoryBotApi.mockImplementation(async (id: number) =>
    [bot, otherBot].find((item) => item.id === id),
  );
});
afterEach(() => vi.resetAllMocks());

function page<T>(results: T[]) {
  return { count: results.length, next: null, previous: null, results };
}

function pendingGroups() {
  type Result = ReturnType<typeof page<TelegramGroup>>;
  let resolve!: (value: Result) => void;
  const promise = new Promise<Result>((accept) => {
    resolve = accept;
  });
  return { promise, resolve };
}

async function mountDirectory(path: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        component: CommerceUsers,
        name: 'CommerceUsers',
        path: '/admin/commerce/users',
      },
      {
        component: Users,
        name: 'TelegramUsers',
        path: '/admin/telegram-users',
      },
      {
        component: Groups,
        name: 'TelegramGroups',
        path: '/admin/telegram-groups',
      },
      {
        component: GroupMembers,
        name: 'TelegramGroupMembers',
        path: membersPath,
      },
    ],
  });
  await router.push(path);

  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp({ render: () => h(RouterView) }).use(router);
  app.mount(host);
  return {
    host,
    router,
    unmount: () => {
      app.unmount();
      host.remove();
    },
  };
}

function tableCells(host: HTMLElement) {
  return [...host.querySelectorAll('tbody td')].map((cell) =>
    cell.textContent?.trim(),
  );
}

function openSelect(host: HTMLElement, label: string) {
  const trigger = host
    .querySelector(`[aria-label="${label}"]`)
    ?.closest('.ant-select')
    ?.querySelector('.ant-select-selector');
  if (!trigger) throw new Error(`找不到${label}选择器`);
  trigger.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
}

it(
  '同时逐字显示数字用户 ID 与超出 JavaScript 安全范围的字符串用户 ID',
  { timeout: 30_000 },
  async () => {
    api.getTelegramUsersApi.mockResolvedValue(
      page([
        user,
        { ...user, id: 2, telegram_id: largeUserId, username: 'large_id' },
      ]),
    );

    const { host, unmount } = await mountDirectory('/admin/telegram-users');
    try {
      await vi.waitFor(() =>
        expect(tableCells(host)).toEqual(
          expect.arrayContaining([bot.name, '42', largeUserId]),
        ),
      );
      expect(host.textContent).not.toContain('余额');
      expect(host.textContent).not.toContain('通知参数');
    } finally {
      unmount();
    }
  },
);

it('超级管理员的普通用户列表不显示通知参数或商城余额', async () => {
  api.getTelegramUsersApi.mockResolvedValue(
    page([{ ...user, trx_balance: '0.000001', usdt_balance: '1234.5678' }]),
  );
  const { host, unmount } = await mountDirectory('/admin/telegram-users');
  try {
    await vi.waitFor(() => expect(tableCells(host)).toContain(bot.name));
    expect(host.textContent).not.toContain('通知参数');
    expect(host.textContent).not.toContain('推送内容');
    expect(host.textContent).not.toContain('余额');
    expect(host.textContent).not.toContain('1234.5678');
    expect(tableCells(host)).toContain(bot.name);
  } finally {
    unmount();
  }
});

it('订单用户余额保留完整精度，区分零和未知，权限撤销后隐藏两列', async () => {
  const allowed = shallowRef(true);
  const commerce = shallowRef(true);
  moduleEnabled.mockImplementation(
    (key) => key !== 'commerce' || commerce.value,
  );
  can.mockImplementation(
    (capability: string) => capability !== 'commerce.orders' || allowed.value,
  );
  api.getTelegramUsersApi.mockResolvedValue(
    page<TelegramUser>([
      {
        ...user,
        trx_available: '0',
        trx_balance: '0.000001',
        trx_frozen: '0.000001',
        usdt_available: '9007199254.740992',
        usdt_balance: '9007199254.740993',
        usdt_frozen: '0.000001',
      },
      {
        ...user,
        id: 2,
        telegram_id: 43,
        trx_available: '0',
        trx_balance: '0',
        trx_frozen: '0',
        usdt_available: '0',
        usdt_balance: '0',
        usdt_frozen: '0',
      },
    ]),
  );
  const { host, router, unmount } = await mountDirectory(
    '/admin/commerce/users',
  );
  try {
    const balances = () =>
      Array.from(host.querySelectorAll('td .tabular-nums'), (cell) =>
        Array.from(cell.children, (line) => line.textContent?.trim()),
      );
    await vi.waitFor(() =>
      expect(balances()).toEqual([
        ['账面 0.000001', '冻结 0.000001', '可用 0'],
        ['账面 9007199254.740993', '冻结 0.000001', '可用 9007199254.740992'],
        ['账面 0', '冻结 0', '可用 0'],
        ['账面 0', '冻结 0', '可用 0'],
      ]),
    );
    expect(host.textContent).toContain('TRX 余额');
    expect(host.textContent).toContain('USDT 余额');
    allowed.value = false;
    await vi.waitFor(() => expect(host.textContent).not.toContain('余额'));
    expect(host.textContent).not.toContain('9007199254.740993');
    expect(host.textContent).not.toContain('9007199254.740992');
    expect(balances()).toEqual([]);
    expect(host.textContent).not.toContain('0.000001');

    api.getTelegramUsersApi.mockResolvedValue(
      page<TelegramUser>([
        {
          ...user,
          bot: otherBot.id,
          bot_name: otherBot.name,
          trx_balance: null,
          usdt_balance: null,
        },
      ]),
    );
    await router.replace('/admin/commerce/users?bot=202');
    allowed.value = true;
    await vi.waitFor(() => expect(tableCells(host)).toContain(otherBot.name));
    await vi.waitFor(() =>
      expect(tableCells(host).filter((text) => text === '—')).toHaveLength(2),
    );
    expect(tableCells(host)).not.toContain('0');
    expect(balances()).toEqual([]);
    expect(host.querySelector<HTMLButtonElement>('td button')?.disabled).toBe(
      true,
    );
    commerce.value = false;
    await vi.waitFor(() => expect(tableCells(host)).toEqual([]));
  } finally {
    unmount();
  }
});

it(
  '原样显示负群组 ID，并用本地群组主键深链加载成员',
  { timeout: 45_000 },
  async () => {
    const member: TelegramGroupMember = {
      bot: bot.id,
      bot_name: bot.name,
      first_name: '测试成员',
      first_spoke_at: '2026-12-12T00:00:00Z',
      group: group.id,
      group_telegram_id: largeGroupId,
      group_title: '',
      id: 1,
      last_name: '',
      last_spoke_at: '2026-12-12T00:00:00Z',
      message_count: 1,
      telegram_user_id: largeUserId,
      user: 2,
      username: 'large_id',
    };
    api.getTelegramGroupsApi.mockResolvedValue(page([group]));
    api.getTelegramGroupApi.mockResolvedValue(group);
    api.getTelegramGroupMembersApi.mockResolvedValue(page([member]));

    const { host, router, unmount } = await mountDirectory(
      '/admin/telegram-groups',
    );
    try {
      await vi.waitFor(() => expect(tableCells(host)).toContain(largeGroupId));
      const viewMembers = [...host.querySelectorAll('button')].find(
        (button) => button.textContent?.trim() === '查看成员',
      );
      if (!viewMembers) throw new Error('找不到查看成员按钮');
      viewMembers.click();

      await vi.waitFor(() =>
        expect(tableCells(host)).toEqual(
          expect.arrayContaining([largeGroupId, largeUserId]),
        ),
      );
      expect(router.currentRoute.value.fullPath).toBe(
        `${membersPath}?bot=101&group=301`,
      );
      expect(api.getTelegramGroupApi).toHaveBeenCalledWith(301, 101);
      expect(api.getTelegramGroupMembersApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: 101, group: 301 }),
      );
    } finally {
      unmount();
    }
  },
);

it.each([
  ['/admin/telegram-users', api.getTelegramUsersApi],
  ['/admin/commerce/users', api.getTelegramUsersApi],
  ['/admin/telegram-groups', api.getTelegramGroupsApi],
  [membersPath, api.getTelegramGroupMembersApi],
] as const)(
  '目录 %s 按默认机器人请求，显式无效的机器人不能回退到全局列表',
  async (path, query) => {
    query.mockResolvedValue(page([]));
    const { router, host, unmount } = await mountDirectory(path);
    try {
      await vi.waitFor(() =>
        expect(query).toHaveBeenCalledWith(
          expect.objectContaining({ bot: bot.id }),
        ),
      );
      await router.replace({ path, query: { bot: '999' } });
      await vi.waitFor(() =>
        expect(host.textContent).toContain('机器人不存在'),
      );
      expect(query).toHaveBeenCalledTimes(1);
      await router.replace({ path, query: { bot: String(otherBot.id) } });
      await vi.waitFor(() =>
        expect(query).toHaveBeenLastCalledWith(
          expect.objectContaining({ bot: otherBot.id, page: 1 }),
        ),
      );
      const input = host.querySelector<HTMLInputElement>(
        'input[aria-label^="搜索"]',
      );
      assert(input);
      input.value = '示例';
      input.dispatchEvent(new Event('input', { bubbles: true }));
      const search = await vi.waitFor(() => {
        const button = host.querySelector<HTMLButtonElement>(
          'button[aria-label="搜索"]',
        );
        assert(button);
        return button;
      });
      search.click();
      await vi.waitFor(() =>
        expect(query).toHaveBeenLastCalledWith(
          expect.objectContaining({ bot: otherBot.id, search: '示例' }),
        ),
      );
    } finally {
      unmount();
    }
  },
);

it('切换机器人后忽略原群组和过期列表，成员链接只保留新机器人的群组', async () => {
  const late = pendingGroups();
  const second = {
    ...group,
    bot: otherBot.id,
    bot_name: otherBot.name,
    id: 302,
    title: '新群组',
  };
  api.getTelegramGroupsApi
    .mockReturnValueOnce(late.promise)
    .mockResolvedValue(page([second]));
  api.getTelegramGroupApi.mockResolvedValue(second);
  api.getTelegramGroupMembersApi.mockResolvedValue(page([]));
  const { host, router, unmount } = await mountDirectory(
    '/admin/telegram-groups?bot=101',
  );
  try {
    await vi.waitFor(() =>
      expect(api.getTelegramGroupsApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: 101 }),
      ),
    );
    await router.replace('/admin/telegram-groups?bot=202');
    await vi.waitFor(() => expect(tableCells(host)).toContain('新群组'));
    late.resolve(page([{ ...group, title: '旧群组' }]));
    await late.promise;
    await nextTick();
    expect(tableCells(host)).not.toContain('旧群组');
    expect(tableCells(host)).toContain('新群组');
    const open = [...host.querySelectorAll('button')].find(
      (button) => button.textContent?.trim() === '查看成员',
    );
    assert(open);
    open.click();
    await vi.waitFor(() =>
      expect(api.getTelegramGroupMembersApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: 202, group: 302 }),
      ),
    );
    expect(router.currentRoute.value.query).toEqual({
      bot: '202',
      group: '302',
    });
  } finally {
    unmount();
  }
});

it('在群组成员页面选择另一机器人时移除旧群组条件', async () => {
  api.getTelegramGroupApi.mockResolvedValue(group);
  api.getTelegramGroupMembersApi.mockResolvedValue(page([]));
  const { host, router, unmount } = await mountDirectory(
    `${membersPath}?bot=101&group=301`,
  );
  try {
    await vi.waitFor(() =>
      expect(api.getTelegramGroupMembersApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: 101, group: 301 }),
      ),
    );
    openSelect(host, '选择机器人');
    const option = await vi.waitFor(() => {
      const match = [
        ...document.querySelectorAll<HTMLElement>('.ant-select-item-option'),
      ].find((item) => item.textContent?.includes('另一机器人 · #202'));
      if (!match) throw new Error('找不到另一机器人的选项');
      return match;
    });
    option.click();
    await vi.waitFor(() =>
      expect(api.getTelegramGroupMembersApi).toHaveBeenLastCalledWith({
        bot: 202,
        page: 1,
        page_size: 20,
        search: '',
      }),
    );
    expect(router.currentRoute.value.query).toEqual({ bot: '202' });
    expect(host.textContent).not.toContain(largeGroupId);
  } finally {
    unmount();
  }
});

it('机器人列表为空或目录响应混入其他机器人时不显示记录', async () => {
  api.getDirectoryBotsApi.mockResolvedValueOnce(page([]));
  api.getTelegramGroupsApi.mockResolvedValue(
    page([{ ...group, title: '不应显示的群组' }]),
  );
  const { host, router, unmount } = await mountDirectory(
    '/admin/telegram-groups',
  );
  try {
    await vi.waitFor(() =>
      expect(host.textContent).toContain('选择机器人后查看记录'),
    );
    expect(api.getTelegramGroupsApi).not.toHaveBeenCalled();
    await router.replace('/admin/telegram-groups?bot=202');
    await vi.waitFor(() =>
      expect(host.textContent).toContain('加载失败，请刷新重试'),
    );
    expect(host.textContent).not.toContain('不应显示的群组');
  } finally {
    unmount();
  }
});

it('群组选择器按机器人请求，校验群组归属失败时不显示成员', async () => {
  const late = pendingGroups();
  api.getTelegramGroupApi.mockResolvedValue(group);
  api.getTelegramGroupMembersApi.mockResolvedValue(page([]));
  api.getTelegramGroupsApi
    .mockReturnValueOnce(late.promise)
    .mockResolvedValue(page([{ ...group, title: '当前群组' }]));
  const { host, router, unmount } = await mountDirectory(
    `${membersPath}?bot=202&group=301`,
  );
  try {
    await vi.waitFor(() => expect(host.textContent).toContain('群组不存在'));
    expect(api.getTelegramGroupApi).toHaveBeenCalledWith(301, 202);
    expect(api.getTelegramGroupMembersApi).not.toHaveBeenCalled();
    openSelect(host, '筛选群组');
    await vi.waitFor(() =>
      expect(api.getTelegramGroupsApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: 202 }),
      ),
    );
    await router.replace(`${membersPath}?bot=101`);
    await vi.waitFor(() =>
      expect(api.getTelegramGroupMembersApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: 101 }),
      ),
    );
    expect(api.getTelegramGroupMembersApi).toHaveBeenCalledTimes(1);
    late.resolve(page([{ ...group, bot: otherBot.id, title: '另一群组' }]));
    await late.promise;
    await nextTick();
    openSelect(host, '筛选群组');
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('当前群组'),
    );
    expect(api.getTelegramGroupsApi).toHaveBeenLastCalledWith(
      expect.objectContaining({ bot: 101 }),
    );
    expect(document.body.textContent).not.toContain('另一群组');
  } finally {
    unmount();
  }
});
