import { nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';

import { message } from 'ant-design-vue';
import { afterEach, expect, it, vi } from 'vitest';

import { click, input } from '../commerce/commerce-test-helpers';
import { createPageTestApp } from '../page-test-helpers';
import StaffPage from './index.vue';

const request = vi.hoisted(() => vi.fn());
const session = {
  local_access: true,
  get authenticated() {
    return !this.local_access;
  },
  get user() {
    return this.local_access ? null : { id: '8', username: 'operator' };
  },
};
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) =>
      ['commerce.subscriptions.resolve', 'staff.manage'].includes(key),
    session,
  }),
}));

const command = 'uv run --locked python manage.py createsuperuser';
const employee = {
  id: 1,
  username: 'test-staff',
  name: '员工甲',
  email: 'staff@example.test',
  is_active: true,
  is_superuser: false,
  can_resolve_subscriptions: false,
  roles: [],
};
const admin = {
  ...employee,
  id: 2,
  username: 'test-admin',
  is_superuser: true,
};
let unmount: () => void;

async function mount() {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/admin/staff', component: StaffPage },
      { path: LOGIN_PATH, component: { render: () => null } },
    ],
  });
  await router.push('/admin/staff');
  const host = document.createElement('div');
  document.body.append(host);
  const app = createPageTestApp(StaffPage).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return host;
}

afterEach(() => {
  unmount();
  vi.restoreAllMocks();
  document.body.replaceChildren();
  request.mockReset();
  session.local_access = true;
});

it(
  '本地已有普通员工但没有有效超管时展示初始化命令，新增员工只提供普通角色',
  { timeout: 15_000 },
  async () => {
    request.mockResolvedValueOnce({
      data: {
        has_active_superuser: false,
        can_manage_subscription_grants: true,
        results: [employee],
      },
    });
    const host = await mount();
    await vi.waitFor(() => expect(host.textContent).toContain(command));
    await click('新增员工');
    const selector = await vi.waitFor(() => {
      const el = document.querySelector('[role="dialog"] .ant-select-selector');
      if (!el) throw new Error('未显示角色选择框');
      return el;
    });
    expect(
      document.querySelector('[role="dialog"] input[type="checkbox"]'),
    ).toBeNull();
    selector.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
    await vi.waitFor(() => {
      const options = [...document.querySelectorAll('.ant-select-item-option')];
      expect(options.map((item) => item.textContent?.trim())).toEqual([
        'Bot 只读',
        'Bot 运营',
        'Bot 商城审核',
      ]);
    });
  },
);

it('本地开发身份只能查看超管和已授权员工，仍可编辑普通员工', async () => {
  request.mockResolvedValueOnce({
    data: {
      has_active_superuser: true,
      can_manage_subscription_grants: true,
      results: [
        admin,
        employee,
        {
          ...employee,
          id: 3,
          username: 'resolver',
          can_resolve_subscriptions: true,
        },
      ],
    },
  });
  const host = await mount();
  await vi.waitFor(() => expect(host.textContent).toContain(admin.username));
  const adminRow = host.querySelector(`tr[data-row-key="${admin.id}"]`);
  const staffRow = host.querySelector(`tr[data-row-key="${employee.id}"]`);
  expect(adminRow?.textContent).toContain('超级管理员');
  expect(adminRow?.textContent).not.toContain('未分配');
  expect(adminRow?.querySelector('button')).toBeNull();
  expect(staffRow?.textContent).toContain('未分配');
  expect(staffRow?.textContent).toMatch(/编\s*辑/u);
  const resolver = host.querySelector('tr[data-row-key="3"]');
  expect(resolver?.textContent).toContain('已授权');
  expect(resolver?.querySelector('button')).toBeNull();
  expect(host.textContent).not.toContain(command);
  const login = host.querySelector<HTMLAnchorElement>('a[href]');
  expect(login?.pathname).toBe(LOGIN_PATH);
  expect(new URLSearchParams(login?.search).get('redirect')).toBe(
    '/admin/settings',
  );
});

it('具名超管可编辑超管，身份标识与普通角色可同时展示', async () => {
  session.local_access = false;
  request.mockResolvedValueOnce({
    data: {
      has_active_superuser: true,
      results: [{ ...admin, roles: ['Bot 运营'] }],
    },
  });
  const host = await mount();
  await vi.waitFor(() => expect(host.textContent).toContain(admin.username));
  expect(host.textContent).toContain('超级管理员');
  expect(host.textContent).toContain('Bot 运营');
  expect(host.textContent).toMatch(/编\s*辑/u);
  expect(host.textContent).not.toContain('登录超级管理员');
});

it('调试超管可编辑其他员工，调试身份自身保持只读', async () => {
  session.local_access = false;
  request.mockResolvedValueOnce({
    data: {
      has_active_superuser: false,
      can_manage_subscription_grants: true,
      results: [{ ...admin, is_debug_operator: true }, employee],
    },
  });
  const host = await mount();
  await vi.waitFor(() => expect(host.textContent).toContain(admin.username));
  expect(host.querySelector('tr[data-row-key="2"]')?.textContent).toContain(
    '只读',
  );
  expect(host.querySelector('tr[data-row-key="2"] button')).toBeNull();
  expect(host.querySelector('tr[data-row-key="1"]')?.textContent).toMatch(
    /编\s*辑/u,
  );
});

it('旧版接口未提供超管状态时不根据当前页误报', async () => {
  request.mockResolvedValueOnce({ data: { results: [employee] } });
  const host = await mount();
  await vi.waitFor(() => expect(host.textContent).toContain(employee.username));
  expect(host.textContent).not.toContain(command);
});

it('读取员工列表失败时不提示创建首个超管', async () => {
  request.mockRejectedValueOnce(new Error('offline'));
  const host = await mount();
  await vi.waitFor(() =>
    expect(host.textContent).toContain('无法读取员工列表'),
  );
  expect(host.textContent).not.toContain(command);
});

const reviewer = { ...employee, roles: ['Bot 只读'] };

function page(row: typeof reviewer, manage = true) {
  return {
    data: { count: 1, can_manage_subscription_grants: manage, results: [row] },
  };
}

async function openDialog(action = '编辑') {
  await click(action);
  return vi.waitFor(() => {
    const dialog = document.querySelector<HTMLElement>('[role="dialog"]');
    if (!dialog) throw new Error('未显示员工编辑框');
    return dialog;
  });
}

function element<T extends HTMLElement = HTMLElement>(
  scope: ParentNode,
  selector: string,
) {
  const node = scope.querySelector<T>(selector);
  if (!node) throw new Error(`未显示控件 ${selector}`);
  return node;
}

function checkbox(dialog: HTMLElement) {
  return element<HTMLInputElement>(dialog, 'input[type="checkbox"]');
}

it('分别授权和撤权，只改独立权限，保存后回读最新状态', async () => {
  session.local_access = false;
  const granted = { ...reviewer, can_resolve_subscriptions: true };
  request
    .mockResolvedValueOnce(page(reviewer))
    .mockResolvedValueOnce({ data: granted })
    .mockResolvedValueOnce(page(granted))
    .mockResolvedValueOnce({ data: reviewer })
    .mockResolvedValueOnce(page(reviewer));
  const host = await mount();
  const dialog = await openDialog();
  expect(dialog.textContent).toContain('所有现有和新增机器人');
  expect(checkbox(dialog).checked).toBe(false);
  checkbox(dialog).click();
  await click('保存并授权');
  await vi.waitFor(() => expect(host.textContent).toContain('已授权'));
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    url: '/staff/1/',
    method: 'PATCH',
  });
  expect(request.mock.calls[1]?.[0].data).toEqual({
    can_resolve_subscriptions: true,
  });
  const revoke = await openDialog();
  expect(checkbox(revoke).checked).toBe(true);
  checkbox(revoke).click();
  await click('保存并撤销授权');
  await vi.waitFor(() => expect(host.textContent).toContain('未授权'));
  expect(request.mock.calls[3]?.[0].data).toEqual({
    can_resolve_subscriptions: false,
  });
  expect(host.textContent).toContain('Bot 只读');
  expect(request).toHaveBeenCalledTimes(5);
});

it('改密不重写已有角色和资金授权，也不回显密码', async () => {
  session.local_access = false;
  const granted = { ...reviewer, can_resolve_subscriptions: true };
  request
    .mockResolvedValueOnce(page(granted))
    .mockResolvedValueOnce({ data: granted })
    .mockResolvedValueOnce(page(granted));
  await mount();
  const dialog = await openDialog();
  const password = element<HTMLInputElement>(dialog, 'input[type="password"]');
  expect(password.value).toBe('');
  enter(password, 'synthetic-employee-password');
  await nextTick();
  await click('保存');
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(3));
  expect(request.mock.calls[1]?.[0].data).toEqual({
    password: 'synthetic-employee-password',
  });
  expect(document.querySelector('input[type="password"]')).toBeNull();
});

it('停用保留授权记录，停用后的员工仍可单独撤权，不能再次授权', async () => {
  session.local_access = false;
  const granted = { ...reviewer, can_resolve_subscriptions: true };
  const inactive = { ...granted, is_active: false };
  const cleared = { ...inactive, can_resolve_subscriptions: false };
  request
    .mockResolvedValueOnce(page(granted))
    .mockResolvedValueOnce({ data: null })
    .mockResolvedValueOnce(page(inactive))
    .mockResolvedValueOnce({ data: cleared })
    .mockResolvedValueOnce(page(cleared));
  const host = await mount();
  await click('停用');
  await click('确认停用');
  await vi.waitFor(() =>
    expect(host.textContent).toContain('已停用，授权保留'),
  );
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    url: '/staff/1/',
    method: 'DELETE',
  });
  checkbox(await openDialog()).click();
  await click('保存并撤销授权');
  await vi.waitFor(() => expect(host.textContent).toContain('未授权'));
  expect(request.mock.calls[3]?.[0].data).toEqual({
    can_resolve_subscriptions: false,
  });
  expect(checkbox(await openDialog()).disabled).toBe(true);
});

it('旧版后端或无权授权时不显示资金复选框', async () => {
  session.local_access = false;
  request.mockResolvedValueOnce({ data: { count: 1, results: [reviewer] } });
  await mount();
  const dialog = await openDialog();
  expect(dialog.querySelector('input[type="checkbox"]')).toBeNull();
});

it('可越过第 100 条员工，搜索从第一页开始且不接受晚到的翻页结果', async () => {
  const another = { ...reviewer, username: 'other' };
  let finish!: (response: ReturnType<typeof page>) => void;
  const pending = new Promise((resolve) => {
    finish = resolve;
  });
  request
    .mockResolvedValueOnce({ data: { ...page(reviewer).data, count: 101 } })
    .mockReturnValueOnce(pending)
    .mockResolvedValueOnce(page(another));
  const host = await mount();
  await vi.waitFor(() => expect(host.textContent).toContain(reviewer.username));
  element(host, '.ant-pagination-item-6').click();
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(request.mock.calls[1]?.[0].params).toMatchObject({
    page: 6,
    page_size: 20,
  });
  await input('搜索员工', 'other');
  element(host, 'button[aria-label="搜索"]').click();
  await vi.waitFor(() => expect(host.textContent).toContain('other'));
  expect(request.mock.calls[2]?.[0].params).toMatchObject({
    page: 1,
    page_size: 20,
    search: 'other',
  });
  finish(page(reviewer));
  await pending;
  await nextTick();
  expect(host.textContent).toContain('other');
  expect(host.textContent).not.toContain(reviewer.username);
});

function enter(field: HTMLInputElement, value: string) {
  field.value = value;
  field.dispatchEvent(new Event('input', { bubbles: true }));
}

it('允许在员工列表为空时创建并单独授权，双击只提交一次', async () => {
  session.local_access = false;
  const created = { ...employee, can_resolve_subscriptions: true };
  request
    .mockResolvedValueOnce({
      data: { count: 0, results: [], can_manage_subscription_grants: true },
    })
    .mockResolvedValueOnce({ data: created })
    .mockResolvedValueOnce(page(created));
  const host = await mount();
  const dialog = await openDialog('新增员工');
  enter(
    element<HTMLInputElement>(dialog, 'input[autocomplete="off"]'),
    employee.username,
  );
  enter(
    element<HTMLInputElement>(dialog, 'input[type="password"]'),
    'synthetic-new-password',
  );
  checkbox(dialog).click();
  await nextTick();
  const save = element(dialog, '.ant-modal-footer .ant-btn-primary');
  save.click();
  save.click();
  await vi.waitFor(() => expect(host.textContent).toContain('已授权'));
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    method: 'POST',
    url: '/staff/',
    data: {
      username: employee.username,
      can_resolve_subscriptions: true,
      roles: [],
    },
  });
  expect(request.mock.calls[2]?.[0].params).toMatchObject({
    page: 1,
    search: employee.username,
  });
  expect(request).toHaveBeenCalledTimes(3);
});

it('清空普通角色时保留资金授权，空密码不提交', async () => {
  session.local_access = false;
  const granted = { ...reviewer, can_resolve_subscriptions: true };
  const cleared = { ...granted, roles: [] };
  request
    .mockResolvedValueOnce(page(granted))
    .mockResolvedValueOnce({ data: cleared })
    .mockResolvedValueOnce(page(cleared));
  const host = await mount();
  const dialog = await openDialog();
  element(dialog, '.ant-select-clear').dispatchEvent(
    new MouseEvent('mousedown', { bubbles: true }),
  );
  await click('保存');
  await vi.waitFor(() => expect(host.textContent).toContain('未分配'));
  expect(host.textContent).toContain('已授权');
  expect(request.mock.calls[1]?.[0].data).toEqual({ roles: [] });
});

it('服务端未确认授权时显示核对提示，不误报成功', async () => {
  session.local_access = false;
  const success = vi.spyOn(message, 'success');
  const warning = vi.spyOn(message, 'warning');
  request
    .mockResolvedValueOnce(page(reviewer))
    .mockResolvedValueOnce({ data: reviewer })
    .mockResolvedValueOnce(page(reviewer));
  await mount();
  checkbox(await openDialog()).click();
  await click('保存并授权');
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(3));
  expect(success).not.toHaveBeenCalled();
  expect(warning).toHaveBeenCalledWith(
    expect.stringContaining('未能确认资金权限'),
  );
});
