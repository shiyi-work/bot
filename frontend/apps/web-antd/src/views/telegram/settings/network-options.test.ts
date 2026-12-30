import { createApp, h, nextTick, shallowRef } from 'vue';

import { afterEach, beforeEach, expect, it, vi } from 'vitest';

import NetworkOptions from './NetworkOptions.vue';

const request = vi.hoisted(() => vi.fn());
const current = shallowRef('operator');
const canManage = shallowRef(true);
const saved = vi.fn();
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) => key === 'settings.manage',
    get session() {
      return {
        authenticated: !!current.value,
        can_manage_network_options: canManage.value,
        user: { id: current.value },
      };
    },
  }),
}));

const initial = {
  source: 'environment',
  configured: true,
  invalid: false,
  version: 0,
};
const pending = {
  ...initial,
  key: 'pending',
  url_configured: true,
  api_key_configured: true,
  allowed_hosts: 'node.test',
};
const smtp = {
  ...initial,
  key: 'smtp',
  host: 'mail.test',
  port: 465,
  user_configured: true,
  password_configured: true,
  sender_configured: true,
};
const email = { ...initial, key: 'email', count: 2 };
const webhook = { ...initial, key: 'webhook', count: 0, configured: false };
const list = { data: { options: [pending, smtp, email, webhook] } };
const response = (row: object) => ({
  data: { ...row, version: 1, source: 'database' },
});
const secret = 'synthetic-secret';
const address = 'example@synthetic.test';
const alias = 'synthetic_test_code';
let unmount: (() => void) | undefined;

function mount() {
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp({
    render: () => h(NetworkOptions, { onSaved: saved }),
  });
  app.mount(host);
  unmount = () => app.unmount();
}

function button(label: string) {
  const button = [...document.querySelectorAll('button')].find(
    (el) =>
      el.getAttribute('aria-label')?.replaceAll(/\s+/gu, '') ===
        label.replaceAll(/\s+/gu, '') ||
      el.textContent?.replaceAll(/\s+/gu, '') === label,
  );
  if (!button || button.disabled) throw new Error(`按钮不可用 ${label}`);
  return button;
}

async function click(label: string) {
  const target = await vi.waitFor(() => button(label), { timeout: 4000 });
  target.click();
  await nextTick();
}

function field(label: string) {
  const el = document.querySelector<HTMLInputElement>(
    `input[aria-label="${label}"]`,
  );
  if (!el) throw new Error(`找不到输入框 ${label}`);
  return el;
}

async function input(label: string, value: string) {
  const el = field(label);
  el.value = value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
}

async function check() {
  const el = document.querySelector<HTMLInputElement>(
    '.ant-modal input[type=checkbox]',
  );
  if (!el) throw new Error('找不到确认选项');
  el.click();
  await nextTick();
}

beforeEach(() => {
  current.value = 'operator';
  canManage.value = true;
  request.mockResolvedValue(list);
});

afterEach(() => {
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  request.mockReset();
  saved.mockReset();
});

it('限制非具名会话和非管理身份，忽略上一个管理员的迟到读取', async () => {
  current.value = '';
  canManage.value = false;
  mount();
  await nextTick();
  current.value = 'first';
  await nextTick();
  expect(request).not.toHaveBeenCalled();
  let resolve!: (data: unknown) => void;
  request.mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  canManage.value = true;
  await nextTick();
  expect(request).toHaveBeenCalledTimes(1);
  current.value = 'next';
  await click('编辑SMTP邮件服务器');
  resolve({
    data: { options: [pending, { ...smtp, host: 'old.test' }, email, webhook] },
  });
  await nextTick();
  expect(request.mock.calls[0]?.[0].signal.aborted).toBe(true);
  expect(field('SMTP 主机').value).toBe('mail.test');
  expect(document.body.textContent).not.toContain('old.test');
  canManage.value = false;
  await nextTick();
  expect(document.querySelector('input')).toBeNull();
});

it('两个具名超管之间切换时清空未提交草稿并重读参数', async () => {
  mount();
  await click('编辑SMTP邮件服务器');
  await input('SMTP 密码', secret);
  expect(field('SMTP 密码').value).toBe(secret);
  current.value = 'second-operator';
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(2));
  expect(request.mock.calls[0]?.[0].signal.aborted).toBe(true);
  await click('编辑SMTP邮件服务器');
  expect(field('SMTP 密码').value).toBe('');
  expect(saved).not.toHaveBeenCalled();
});

it('异常或缺组响应不开放编辑，手动重新加载后恢复', async () => {
  request
    .mockResolvedValueOnce({ data: { options: [] } })
    .mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 403, data: { detail: secret } },
    });
  mount();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('无法读取网络参数'),
  );
  await click('刷新参数');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('没有管理网络参数的权限'),
  );
  expect(document.body.textContent).not.toContain(secret);
  await click('刷新参数');
  await click('编辑SMTP邮件服务器');
  expect(field('SMTP 主机').value).toBe('mail.test');
});

it('节点地址和密钥只写，换节点时核对主机名单并要求明确更换或清除密钥', async () => {
  request
    .mockResolvedValueOnce({
      data: {
        options: [
          { ...pending, url: secret, api_key: secret },
          smtp,
          email,
          webhook,
        ],
      },
    })
    .mockResolvedValueOnce(
      response({
        ...pending,
        allowed_hosts: 'fresh.test',
        api_key_configured: false,
      }),
    );
  mount();
  await click('编辑TRON待打包交易池');
  expect(field('交易池专用密钥').value).toBe('');
  expect(field('交易池节点地址').value).toBe('');
  expect(field('交易池节点地址').type).toBe('password');
  const url = 'https://fresh.test:8443/full';
  await input('交易池节点地址', url);
  await click('保存参数');
  expect(document.body.textContent).toContain('加入当前节点');
  await input('HTTPS 允许名单', 'fresh.test');
  await click('保存参数');
  expect(request).toHaveBeenCalledTimes(1);
  expect(document.body.textContent).toContain('明确选择清除密钥');
  await check();
  await click('保存参数');
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    url: '/network-options/pending/',
    method: 'PATCH',
    pageHandlesError: true,
    data: { version: 0, url, api_key: '', allowed_hosts: 'fresh.test' },
  });
  expect(document.body.textContent).toContain('未配置专用密钥');
});

it('公网 HTTP 节点即使在 HTTPS 名单中也不能提交', async () => {
  mount();
  await click('编辑TRON待打包交易池');
  await check();
  for (const host of [
    'node.test',
    'localhost.test',
    '8.8.8.8',
    '172.32.0.1',
    '192.168.1.1.test',
    '[2001:4860:4860::8888]',
    '[::ffff:8.8.8.8]',
  ]) {
    await input('交易池节点地址', `http://${host}:2004`);
    await click('保存参数');
    expect(document.body.textContent).toContain('HTTP 节点仅允许');
    expect(request).toHaveBeenCalledOnce();
  }
});

it.each([
  '127.0.0.1',
  '10.8.0.1',
  '172.16.0.1',
  '192.168.1.2',
  '169.254.2.1',
  '[::1]',
  '[fd00::1]',
  '[fe80::1]',
  '[::ffff:10.0.0.1]',
])('允许本地 HTTP 节点 %s，保存时保留原地址', async (host) => {
  request.mockResolvedValueOnce(list).mockResolvedValueOnce(response(pending));
  mount();
  await click('编辑TRON待打包交易池');
  const url = `http://${host}:2004/rpc`;
  await input('交易池节点地址', url);
  await check();
  await click('保存参数');
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request.mock.calls[1]?.[0].data).toEqual({
    version: 0,
    url,
    api_key: '',
  });
});

it('修改名单不提交原地址或密钥，保存期间不重复写入', async () => {
  request.mockResolvedValueOnce(list).mockResolvedValueOnce(response(pending));
  mount();
  await click('编辑TRON待打包交易池');
  await input('HTTPS 允许名单', 'node.test,second.test');
  const submit = button('保存参数');
  submit.click();
  submit.click();
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request).toHaveBeenCalledTimes(2);
  expect(request.mock.calls[1]?.[0].data).toEqual({
    version: 0,
    allowed_hosts: 'node.test,second.test',
  });
});

it('SMTP 更换主机时重填凭据，仅更换密码时保留其他参数', async () => {
  request.mockResolvedValueOnce(list).mockResolvedValueOnce(response(smtp));
  mount();
  await click('编辑SMTP邮件服务器');
  await input('SMTP 主机', 'other.test');
  await click('保存参数');
  expect(request).toHaveBeenCalledTimes(1);
  expect(document.body.textContent).toContain('更换邮件服务器');
  await input('SMTP 主机', 'mail.test');
  await input('SMTP 用户名', 'other-user');
  await click('保存参数');
  expect(document.body.textContent).toContain('更换用户名');
  await input('SMTP 用户名', '');
  await input('SMTP 密码', secret);
  expect(field('SMTP 密码').type).toBe('password');
  await click('保存参数');
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request.mock.calls[1]?.[0].data).toEqual({
    version: 0,
    password: secret,
  });
  expect(document.body.innerHTML).not.toContain(secret);
});

it('邮箱目标拒绝重复绑定码，替换已有整组须二次确认', async () => {
  request
    .mockResolvedValueOnce(list)
    .mockResolvedValueOnce(response({ ...email, count: 1 }));
  mount();
  await click('编辑邮件接收目标');
  await input('绑定码 1', alias);
  await input('接收目标 1', address);
  await click('添加接收目标');
  await input('绑定码 2', alias);
  await input('接收目标 2', address);
  await click('保存参数');
  expect(document.body.textContent).toContain('绑定码重复');
  await click('移除目标 2');
  await click('保存参数');
  expect(request).toHaveBeenCalledTimes(1);
  expect(document.body.textContent).toContain('请确认替换');
  await check();
  await click('保存参数');
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request.mock.calls[1]?.[0].data).toEqual({
    version: 0,
    targets: { [alias]: address },
  });
  expect(document.body.textContent).toContain('已保存 1 个接收目标');
});

it('Webhook 只允许 HTTPS，服务端错误不回显绑定码、目标或请求详情', async () => {
  request.mockResolvedValueOnce(list).mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 400, data: { detail: secret } },
  });
  mount();
  await click('编辑Webhook接收目标');
  await input('绑定码 1', alias);
  await input('接收目标 1', 'http://notify.test');
  await click('保存参数');
  expect(request).toHaveBeenCalledTimes(1);
  const target = 'https://notify.test/hook';
  await input('接收目标 1', target);
  await click('保存参数');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('参数校验未通过'),
  );
  expect(field('绑定码 1').value).toBe('');
  expect(field('接收目标 1').value).toBe('');
  for (const value of [secret, target, alias])
    expect(document.body.innerHTML).not.toContain(value);
});

it('整组清除前必须确认，取消清除不写，最终只提交 clear 和当前版本', async () => {
  request.mockResolvedValueOnce(list).mockResolvedValueOnce(
    response({
      ...pending,
      configured: false,
      api_key_configured: false,
      url_configured: false,
      allowed_hosts: '',
    }),
  );
  mount();
  await click('编辑TRON待打包交易池');
  await input('交易池专用密钥', secret);
  await click('清除本组');
  await click('返回');
  expect(field('交易池专用密钥').value).toBe('');
  await click('清除本组');
  expect(request).toHaveBeenCalledTimes(1);
  await click('确认清除');
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request.mock.calls[1]?.[0].data).toEqual({ clear: true, version: 0 });
  expect(document.body.textContent).toContain('已清除');
});

it.each([409, 503, 200])(
  '版本冲突或结果不确定时禁止重发，须重读状态 %i',
  async (status) => {
    request.mockResolvedValueOnce(list);
    if (status === 200) request.mockResolvedValueOnce(response(email));
    else
      request.mockRejectedValueOnce({
        isAxiosError: true,
        response: { status, data: { detail: secret } },
      });
    mount();
    await click('编辑SMTP邮件服务器');
    await input('SMTP 密码', secret);
    await click('保存参数');
    await vi.waitFor(() => expect(button('刷新核对')).toBeDefined());
    expect(document.body.innerHTML).not.toContain(secret);
    expect(request).toHaveBeenCalledTimes(2);
    expect(saved).not.toHaveBeenCalled();
    await click('刷新核对');
    await vi.waitFor(() => expect(button('编辑SMTP邮件服务器')).toBeDefined());
    expect(request.mock.calls[2]?.[0].url).toBe('/network-options/');
  },
);

it('不可读的旧交易池配置只能整组重填，允许内网节点与空名单', async () => {
  const missing = {
    ...pending,
    url_configured: false,
    configured: false,
    invalid: true,
    api_key_configured: false,
    allowed_hosts: '',
  };
  request
    .mockResolvedValueOnce({
      data: { options: [missing, smtp, email, webhook] },
    })
    .mockResolvedValueOnce(
      response({ ...pending, api_key_configured: false, allowed_hosts: '' }),
    );
  mount();
  await click('编辑TRON待打包交易池');
  expect(document.body.textContent).toContain('需修复');
  await click('保存参数');
  expect(request).toHaveBeenCalledOnce();
  await input('交易池节点地址', 'http://localhost:2004');
  await click('保存参数');
  await vi.waitFor(() => expect(saved).toHaveBeenCalledOnce());
  expect(request.mock.calls[1]?.[0].data).toEqual({
    version: 0,
    url: 'http://localhost:2004',
    allowed_hosts: '',
    api_key: '',
  });
});

it('绑定码及接收地址不能被控件截断后提交', async () => {
  mount();
  await click('编辑Webhook接收目标');
  expect(field('绑定码 1').hasAttribute('maxlength')).toBe(false);
  expect(field('接收目标 1').hasAttribute('maxlength')).toBe(false);
  await input('绑定码 1', 'A'.repeat(65));
  await input('接收目标 1', `https://notify.test/${'a'.repeat(2048)}`);
  await click('保存参数');
  expect(document.body.textContent).toContain('绑定码格式有误');
  await input('绑定码 1', alias);
  await click('保存参数');
  expect(document.body.textContent).toContain('接收地址格式有误');
  expect(request).toHaveBeenCalledOnce();
});

it('保存过程中更换管理员，销毁表单且不采纳上一会话的写入回包', async () => {
  let resolve!: (data: unknown) => void;
  request.mockResolvedValueOnce(list).mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  mount();
  await click('编辑SMTP邮件服务器');
  await input('SMTP 密码', secret);
  await click('保存参数');
  expect(request).toHaveBeenCalledTimes(2);
  current.value = 'other-admin';
  await vi.waitFor(() => expect(button('编辑SMTP邮件服务器')).toBeDefined());
  resolve(response({ ...smtp, host: 'previous.test' }));
  await nextTick();
  await click('编辑SMTP邮件服务器');
  expect(saved).not.toHaveBeenCalled();
  expect(field('SMTP 主机').value).toBe(smtp.host);
  expect(field('SMTP 密码').value).toBe('');
});
