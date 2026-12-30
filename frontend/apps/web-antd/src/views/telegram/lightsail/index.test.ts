import type { LightsailAccount, LightsailInstance } from '#/api/lightsail';

import { createApp, nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { afterEach, assert, expect, it, vi } from 'vitest';

import {
  button,
  choose,
  click,
  input,
} from '../commerce/commerce-test-helpers';
import Lightsail from './index.vue';
import { pendingResponse } from './pending-response';

const request = vi.hoisted(() => vi.fn());
const allowed = shallowRef(true);
const enabledModule = shallowRef(true);
const settingsAccess = shallowRef(false);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (code: string) =>
      allowed.value &&
      (code === 'lightsail.manage' ||
        (settingsAccess.value && code === 'settings.manage')),
    moduleEnabled: (key: string) =>
      enabledModule.value && ['lightsail', 'settings'].includes(key),
    session: { user: { id: '3' } },
  }),
}));

const account: LightsailAccount = {
  access_key_hint: '••••1234',
  enabled: true,
  id: 2,
  name: '甲',
  region: 'us-east-1',
  updated_at: '',
  version: 5,
};
const other = { ...account, id: 8, name: '乙', version: 7 };
const instance: LightsailInstance = {
  name: 'web-01',
  state: 'running',
  identity: 'a'.repeat(64),
  zone: 'us-east-1a',
  blueprint_id: 'test',
  bundle_id: 'small',
  created_at: '',
  private_ip: '',
  public_ip: '192.0.2.1',
};
const path = '/lightsail/accounts/';
const directory = (accounts = [account, other], network_enabled = true) => ({
  data: { accounts, network_enabled, regions: ['ap-southeast-1', 'us-east-1'] },
});
const list = (...instances: LightsailInstance[]) => ({ data: { instances } });
const body = () => document.body.textContent;
const writes = () => request.mock.calls.filter(([config]) => config.method);
const accessKey = 'SYNTHETICKEY'.repeat(2);
const secretKey = 'fake'.repeat(10);
let unmount: () => void;

function mount(enabled = true) {
  allowed.value = enabled;
  const app = createApp(Lightsail);
  if (settingsAccess.value) {
    app.use(
      createRouter({
        history: createMemoryHistory(),
        routes: [{ path: '/', alias: '/admin/settings', component: Lightsail }],
      }),
    );
  }
  const host = document.createElement('div');
  document.body.append(host);
  app.mount(host);
  unmount = () => app.unmount();
}

afterEach(() => {
  unmount();
  enabledModule.value = true;
  settingsAccess.value = false;
  request.mockReset();
  document.body.replaceChildren();
});

it(
  '无权限时不请求，撤权时清空实例和待确认操作',
  { timeout: 15_000 },
  async () => {
    request
      .mockResolvedValueOnce(directory())
      .mockResolvedValueOnce(list(instance));
    mount(false);
    expect(request).not.toHaveBeenCalled();
    allowed.value = true;
    await click('重启');
    const confirm = button('确认重启');
    assert(confirm);
    allowed.value = false;
    await nextTick();
    confirm.click();
    expect(body()).not.toContain(instance.name);
    expect(writes()).toHaveLength(0);
  },
);

it(
  '停用光帆模块会清除密钥表单，再次开启后重新加载',
  { timeout: 15_000 },
  async () => {
    request.mockResolvedValue(directory([], false));
    mount();
    await vi.waitFor(() => expect(body()).toContain('还没有 AWS 账号'));
    expect(body()).not.toContain('网络调用');
    expect(body()).not.toContain('ENABLE_AWS_LIGHTSAIL_NETWORK');
    expect(
      document.querySelector('a[href="/admin/settings?tab=network"]'),
    ).toBeNull();
    await click('添加账号');
    await input('Secret Access Key', secretKey);
    enabledModule.value = false;
    await nextTick();
    expect(button('保存账号')).toBeUndefined();
    enabledModule.value = true;
    await click('添加账号');
    expect(
      document.querySelector<HTMLInputElement>(
        '[aria-label="Secret Access Key"]',
      )?.value,
    ).toBe('');
    expect(request).toHaveBeenCalledTimes(2);
  },
);

it('仅根据账号启用状态、区域和权限加载实例，不再请求旧网络开关', async () => {
  settingsAccess.value = true;
  request
    .mockResolvedValueOnce(directory([account]))
    .mockResolvedValueOnce(list(instance));
  mount();
  await vi.waitFor(() => expect(body()).toContain(instance.name));
  expect(request).toHaveBeenCalledTimes(2);
  expect(writes()).toHaveLength(0);
  enabledModule.value = false;
  await nextTick();
  expect(button('重启')).toBeUndefined();
});

it('添加账号，验证密钥对，保存后不再回显', { timeout: 15_000 }, async () => {
  request
    .mockResolvedValueOnce(directory([], false))
    .mockResolvedValueOnce({ data: account })
    .mockResolvedValueOnce(directory([account]))
    .mockResolvedValueOnce(list(instance));
  mount();
  await click('添加账号');
  await input('账号名称', account.name);
  await input('Access Key ID', accessKey);
  await click('保存账号');
  expect(body()).toContain('请同时填写');
  await input('Secret Access Key', secretKey);
  await click('保存账号');
  expect(writes()[0]?.[0]).toMatchObject({
    url: path,
    method: 'POST',
    data: {
      name: account.name,
      access_key_id: accessKey,
      secret_access_key: secretKey,
      region: 'ap-southeast-1',
      enabled: true,
    },
  });
  await click('编辑账号');
  for (const key of ['Access Key ID', 'Secret Access Key']) {
    expect(
      document.querySelector<HTMLInputElement>(`[aria-label="${key}"]`)?.value,
    ).toBe('');
  }
  expect(body()).not.toContain(secretKey);
  expect(request).toHaveBeenCalledTimes(4);
});

it(
  '保留原密钥，编辑只发送变化项和原版本，停用的账号无法请求 AWS',
  { timeout: 15_000 },
  async () => {
    const disabled = { ...account, version: 6, enabled: false };
    request
      .mockResolvedValueOnce(directory())
      .mockResolvedValueOnce(list(instance))
      .mockResolvedValueOnce({ data: disabled })
      .mockResolvedValueOnce(directory([disabled, other]));
    mount();
    await click('编辑账号');
    document
      .querySelector<HTMLButtonElement>('[aria-label="启用账号"]')!
      .click();
    await nextTick();
    await click('保存账号');
    await vi.waitFor(() => expect(body()).toContain('此账号已停用'));
    expect(writes()[0]?.[0]).toMatchObject({
      url: `${path}2/`,
      method: 'PATCH',
    });
    expect(writes()[0]?.[0].data).toEqual({ enabled: false, version: 5 });
    expect(request).toHaveBeenCalledTimes(4);
    expect(button('新建实例')).toBeUndefined();
  },
);

it(
  '移除本地账号需二次确认，只发带版本的账号删除请求',
  { timeout: 15_000 },
  async () => {
    request
      .mockResolvedValueOnce(directory([{ ...account, enabled: false }]))
      .mockResolvedValueOnce({ data: null })
      .mockResolvedValueOnce(directory([]));
    mount();
    await click('编辑账号');
    await click('移除本地账号');
    expect(body()).toContain('云端实例会继续运行和计费');
    expect(writes()).toHaveLength(0);
    await click('确认移除');
    expect(writes()[0]?.[0]).toMatchObject({
      url: `${path}2/`,
      method: 'DELETE',
      params: { version: 5 },
    });
    await vi.waitFor(() => expect(body()).toContain('还没有 AWS 账号'));
  },
);

it(
  '账号和区域切换隔离迟到的响应，停止请求只发给当前目标',
  { timeout: 15_000 },
  async () => {
    const original = pendingResponse();
    const previous = pendingResponse();
    const target = { ...instance, name: 'web-03', identity: 'b'.repeat(64) };
    request
      .mockResolvedValueOnce(directory())
      .mockReturnValueOnce(original.promise)
      .mockReturnValueOnce(previous.promise)
      .mockResolvedValueOnce(list(target))
      .mockResolvedValueOnce({
        data: { operation_id: 'test-operation', status: 'Started' },
      })
      .mockResolvedValueOnce(list({ ...target, state: 'stopping' }));
    mount();
    await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(2));
    await choose('AWS 账号', '乙 · ••••1234');
    await choose('AWS 区域', 'ap-southeast-1');
    await vi.waitFor(() => expect(body()).toContain(target.name));
    previous.resolve(list({ ...instance, name: 'web-02' }));
    original.resolve(list(instance));
    await nextTick();
    await click('停止');
    expect(body()).not.toMatch(/web-0[12]/u);
    await click('确认停止');
    expect(writes()[0]?.[0]).toMatchObject({
      url: `${path}8/actions/`,
      method: 'POST',
      data: {
        version: 7,
        region: 'ap-southeast-1',
        confirm: true,
        action: 'stop',
        name: target.name,
        identity: target.identity,
      },
    });
    expect(writes()[0]?.[0].data).not.toHaveProperty('confirm_name');
    await vi.waitFor(() => expect(body()).toContain('停止中'));
    expect(body()).toContain('已受理');
    expect(button('启动')).toBeUndefined();
    expect(button('重启')).toBeUndefined();
  },
);

it(
  '删除实例必须精确输入名称，双击只发一次，超时只重读',
  { timeout: 15_000 },
  async () => {
    const write = pendingResponse();
    request
      .mockResolvedValueOnce(directory())
      .mockResolvedValueOnce(list(instance))
      .mockReturnValueOnce(write.promise)
      .mockResolvedValueOnce(list());
    mount();
    await click('删除');
    await input('确认实例名称', 'Web-01');
    expect(button('确认删除')?.disabled).toBe(true);
    await input('确认实例名称', instance.name);
    const confirm = button('确认删除');
    assert(confirm);
    confirm.click();
    confirm.click();
    await nextTick();
    expect(writes()).toHaveLength(1);
    expect(writes()[0]?.[0]).toMatchObject({
      url: `${path}2/actions/`,
      data: {
        version: 5,
        region: account.region,
        action: 'delete',
        confirm: true,
        name: instance.name,
        confirm_name: instance.name,
        identity: instance.identity,
        request_id: expect.stringMatching(/^[a-f0-9-]{36}$/u),
      },
    });
    write.reject(new Error('模拟中断'));
    await vi.waitFor(() => expect(body()).toContain('该区域暂无实例'));
    expect(body()).toContain('结果未知');
    expect(writes()).toHaveLength(1);
  },
);

it(
  '读取失败与空结果分开显示，刷新后停止的实例只允许启动和删除',
  { timeout: 15_000 },
  async () => {
    request
      .mockRejectedValueOnce(new Error('模拟加载失败'))
      .mockResolvedValueOnce(directory())
      .mockRejectedValueOnce(new Error('模拟加载失败'))
      .mockResolvedValueOnce(list({ ...instance, state: 'stopped' }));
    mount();
    await click('重试');
    await vi.waitFor(() => expect(body()).toContain('读取实例失败'));
    expect(body()).not.toContain('该区域暂无实例');
    await click('刷新实例');
    await vi.waitFor(() => expect(button('启动')).toBeDefined());
    expect(button('停止')).toBeUndefined();
    expect(button('重启')).toBeUndefined();
    expect(button('删除')).toBeDefined();
  },
);
