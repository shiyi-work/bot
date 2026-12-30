import { createApp, nextTick, shallowRef } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { afterEach, expect, it, vi } from 'vitest';

import { button, choose, click } from '../commerce/commerce-test-helpers';
import PrivateNotices from './index.vue';

const request = vi.hoisted(() => vi.fn());
const session = shallowRef('7');
const network = vi.hoisted(() =>
  vi.fn().mockResolvedValue({ broadcast_ready: true }),
);
vi.mock('#/api/runtime-status', () => ({ getRuntimeStatusApi: network }));
const allowed = shallowRef(true);
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) => key !== 'broadcasts.manage' || allowed.value,
    moduleEnabled: () => true,
    get session() {
      return { user: { id: session.value } };
    },
  }),
}));

const path = '/admin/private-notices';
const recipientPrompt = '搜索姓名、@用户名或 Telegram ID';
const bot = {
  credential_configured: true,
  enabled: true,
  id: 101,
  name: '合成机器人',
  telegram_id: '9007199254740993',
};
const user = {
  id: 501,
  first_name: '小林',
  last_name: '',
  username: 'first',
  telegram_id: '9007199254740995',
};
const second = {
  ...user,
  id: 502,
  username: 'second',
  telegram_id: '9007199254740996',
};
const firstLabel = `小林 · @first · Telegram ID ${user.telegram_id}`;
const secondLabel = `小林 · @second · Telegram ID ${second.telegram_id}`;
const draft = { bot: bot.id, text: '你好\n<b>只发一人</b>🌿', user: user.id };
const preview = {
  ...draft,
  bot_name: bot.name,
  telegram_bot_id: bot.telegram_id,
  confirmation: '合成单人确认凭证',
  total: 1,
};
const job = {
  ...draft,
  bot_name: bot.name,
  telegram_bot_id: bot.telegram_id,
  request_id: 'one-message',
  total: 1,
  sent: 0,
  sending: 0,
  pending: 1,
  failed: 0,
  cancelled: 0,
  unknown: 0,
  created_at: '2026-12-21T12:30:00Z',
  cancelled_at: null,
};
const page = (results: unknown[] = [], next: null | string = null) => ({
  data: { count: results.length, next, previous: null, results },
});
const listPath = '/broadcasts/private-recipients/';
const historyPath = '/broadcasts/private-history/';
const previewPath = '/broadcasts/private-preview/';
const sendPath = '/broadcasts/private-send/';
let unmount: (() => void) | undefined;

async function mount(id = '101') {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path, name: 'TelegramPrivateNotices', component: PrivateNotices },
      { path: '/admin/settings', component: { template: '<div />' } },
      { path: '/admin/bark', component: { template: '<div />' } },
    ],
  });
  await router.push({ path, query: { bot: id } });
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(PrivateNotices).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return router;
}

function field() {
  return document.querySelector<HTMLTextAreaElement>('#private-message-text');
}

async function edit(value: string) {
  const area = field();
  if (!area) throw new Error('无法编辑私聊消息');
  area.value = value;
  area.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
}

async function selectFirst() {
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([user, second]))
    .mockResolvedValueOnce(page());
  const router = await mount();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(bot.telegram_id),
  );
  await choose(recipientPrompt, firstLabel);
  await vi.waitFor(() => expect(field()).toBeTruthy());
  return router;
}

afterEach(() => {
  unmount?.();
  unmount = undefined;
  request.mockReset();
  document.body.replaceChildren();
  session.value = '7';
  allowed.value = true;
});

it('精确选择机器人和同名用户，预览后仅发送单人请求，凭证重试不变并按人取消任务', async () => {
  const router = await selectFirst();
  expect(router.currentRoute.value.query).toEqual({ bot: '101' });
  expect(request.mock.calls[0]?.[0].url).toBe('/bots/101/');
  expect(request.mock.calls[1]?.[0]).toMatchObject({
    url: listPath,
    params: { bot: 101, search: '', page: 1, page_size: 20 },
  });
  expect(request.mock.calls[2]?.[0]).toMatchObject({
    url: historyPath,
    params: { bot: 101, user: 501, page: 1 },
  });
  await edit(' ');
  expect(button('预览消息')?.disabled).toBe(true);
  await edit('😀'.repeat(2048));
  expect(document.body.textContent).toContain('4096 / 4096');
  expect(button('预览消息')?.disabled).toBe(false);
  await edit('😀'.repeat(4096));
  expect(document.body.textContent).toContain('8192 / 4096');
  expect(button('预览消息')?.disabled).toBe(true);
  await edit('🌿'.repeat(4097));
  expect(button('预览消息')?.disabled).toBe(true);
  await edit(draft.text);
  request
    .mockResolvedValueOnce({ data: preview })
    .mockRejectedValueOnce(new Error('连接中断'))
    .mockResolvedValueOnce(page())
    .mockResolvedValueOnce({ data: job })
    .mockResolvedValueOnce(page([job]))
    .mockResolvedValueOnce({ data: { ...job, cancelled: 1, pending: 0 } })
    .mockResolvedValueOnce(page([{ ...job, cancelled: 1, pending: 0 }]));
  await click('预览消息');
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      firstLabel,
    ),
  );
  expect(document.querySelector('.ant-modal')?.textContent).toContain(
    bot.telegram_id,
  );
  expect(document.querySelector('.private-message-preview')?.textContent).toBe(
    draft.text,
  );
  expect(document.querySelector('.private-message-preview b')).toBeNull();
  expect(request).toHaveBeenCalledTimes(4);
  expect(request.mock.calls[3]?.[0]).toMatchObject({
    url: previewPath,
    data: draft,
  });
  await click('确认发送');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('提交结果未知'),
  );
  expect(field()?.disabled).toBe(true);
  expect(button('预览消息')).toBeUndefined();
  // 投递进程可能在原单已写入后暂停。原凭证仍可用于核对结果。
  network.mockResolvedValueOnce({ broadcast_ready: false });
  const visibility = vi.spyOn(document, 'visibilityState', 'get');
  try {
    visibility.mockReturnValue('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    visibility.mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('消息投递未就绪'),
    );
  } finally {
    visibility.mockRestore();
  }
  await click('重试原请求');
  await vi.waitFor(() => expect(field()?.value).toBe(''));
  for (const index of [4, 6])
    expect(request.mock.calls[index]?.[0]).toMatchObject({
      url: sendPath,
      method: 'POST',
      data: { ...draft, confirmation: preview.confirmation },
    });
  await click('取消发送');
  await click('确认取消');
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain('已取消'),
  );
  expect(request.mock.calls[8]?.[0]).toMatchObject({
    url: '/broadcasts/one-message/cancel/',
    data: { bot: 101, user: 501 },
  });
  expect(request.mock.calls.map(([config]) => config.url)).not.toContain(
    '/broadcasts/',
  );
});

it('拒绝人数、身份或内容不一致的预览，明确的 409 保留草稿且重新预览', async () => {
  await selectFirst();
  await edit(draft.text);
  for (const invalid of [
    { user: 502 },
    { total: 2 },
    { telegram_bot_id: '2' },
    { bot: 2 },
    { text: '其他内容' },
    { confirmation: null },
  ]) {
    request.mockResolvedValueOnce({ data: { ...preview, ...invalid } });
    await click('预览消息');
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('预览与当前收件人'),
    );
    expect(button('确认发送')).toBeUndefined();
  }
  request.mockResolvedValueOnce({ data: preview }).mockRejectedValueOnce({
    isAxiosError: true,
    response: { status: 409, data: { detail: '私聊关系已变化，请重新预览。' } },
  });
  await click('预览消息');
  await click('确认发送');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('私聊关系已变化'),
  );
  expect(field()?.value).toBe(draft.text);
  expect(button('预览消息')?.disabled).toBe(false);
  expect(button('重试原请求')).toBeUndefined();
});

it('投递任务未就绪时禁止新单发，保留正文与历史记录', async () => {
  network.mockResolvedValueOnce({ broadcast_ready: false });
  await selectFirst();
  await edit(draft.text);
  await vi.waitFor(() => expect(button('预览消息')?.disabled).toBe(true));
  expect(field()?.value).toBe(draft.text);
  expect(document.body.textContent).toContain('消息投递未就绪');
  expect(
    request.mock.calls.some(([payload]) => payload.url === historyPath),
  ).toBe(true);
  expect(
    request.mock.calls.some(([payload]) => payload.url === previewPath),
  ).toBe(false);
});

it('编辑正文或切换收件人时撤销未完成的预览，拒绝跨用户的历史', async () => {
  await selectFirst();
  for (const change of ['编辑', '换人']) {
    let resolve!: (result: unknown) => void;
    request.mockReturnValueOnce(
      new Promise((done) => {
        resolve = done;
      }),
    );
    await edit(draft.text);
    await click('预览消息');
    const signal = request.mock.calls.at(-1)?.[0].signal as AbortSignal;
    if (change === '编辑') await edit('修改后的消息');
    else {
      request.mockResolvedValueOnce(page([job]));
      await choose(recipientPrompt, secondLabel);
      await vi.waitFor(() => expect(field()?.value).toBe(''));
      expect(request.mock.calls.at(-1)?.[0]).toMatchObject({
        url: historyPath,
        params: { bot: 101, user: 502 },
      });
      await vi.waitFor(() =>
        expect(document.body.textContent).toContain('无法获取发送记录'),
      );
      expect(document.body.textContent).not.toContain(job.text);
    }
    expect(signal.aborted).toBe(true);
    resolve({ data: preview });
    await nextTick();
    expect(button('确认发送')).toBeUndefined();
  }
});

it('切换账号、撤销权限和切换至无效机器人都清除旧数据', async () => {
  const router = await selectFirst();
  await edit('旧账号的草稿');
  request.mockResolvedValueOnce({ data: bot });
  session.value = '8';
  await vi.waitFor(() => expect(field()).toBeNull());
  expect(document.body.textContent).not.toContain(firstLabel);
  await router.replace({ path, query: { bot: 'bad' } });
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('机器人不存在'),
  );
  request.mockResolvedValueOnce({ data: { ...bot, id: 7, enabled: false } });
  await router.replace({ path, query: { bot: '7' } });
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('请先启用机器人'),
  );
  allowed.value = false;
  await nextTick();
  expect(document.querySelector('.ant-select')).toBeNull();
  expect(request).toHaveBeenCalledTimes(5);
});

it('收件人按所选机器人分页，精确搜索时忽略过期响应且不自动选中', async () => {
  let resolve!: (result: unknown) => void;
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([user], 'second'))
    .mockResolvedValueOnce(page([second]))
    .mockReturnValueOnce(
      new Promise((done) => {
        resolve = done;
      }),
    )
    .mockResolvedValueOnce(page([user]));
  await mount();
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(bot.telegram_id),
  );
  const recipient = document
    .querySelector(`[aria-label="${recipientPrompt}"]`)
    ?.closest('.ant-select');
  const input = recipient?.querySelector('input');
  if (!input) throw new Error('无法输入搜索内容');
  recipient
    ?.querySelector('.ant-select-selector')
    ?.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  await click('加载更多');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(secondLabel),
  );
  expect(request.mock.calls[2]?.[0]).toMatchObject({
    url: listPath,
    params: { bot: bot.id, page: 2 },
  });
  for (const search of ['@second', user.telegram_id]) {
    input.value = search;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await vi.waitFor(() =>
      expect(request.mock.calls.at(-1)?.[0]).toMatchObject({
        url: listPath,
        params: { bot: bot.id, page: 1, search },
      }),
    );
  }
  expect(request.mock.calls[3]?.[0].signal.aborted).toBe(true);
  resolve(page([second]));
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain(firstLabel),
  );
  expect(document.body.textContent).not.toContain(secondLabel);
  expect(field()).toBeNull();
});

it('提交回包收件人不符时保留原确认，后续 409 也不会自行重新预览', async () => {
  await selectFirst();
  request
    .mockResolvedValueOnce({ data: preview })
    .mockResolvedValueOnce({ data: { ...job, user: 502 } })
    .mockResolvedValueOnce(page())
    .mockRejectedValueOnce({ isAxiosError: true, response: { status: 409 } })
    .mockResolvedValueOnce(page());
  await edit(draft.text);
  await click('预览消息');
  await click('确认发送');
  await click('重试原请求');
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(8));
  expect(field()?.disabled).toBe(true);
  expect(request.mock.calls[4]?.[0].data).toEqual(
    request.mock.calls[6]?.[0].data,
  );
  await click('已核对，清空本次消息');
  expect(field()?.value).toBe('');
  expect(field()?.disabled).toBe(false);
  expect(
    request.mock.calls.filter(([config]) => config.url === previewPath),
  ).toHaveLength(1);
});
