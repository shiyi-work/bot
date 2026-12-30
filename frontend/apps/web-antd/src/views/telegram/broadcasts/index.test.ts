import type { Broadcast } from '#/api/broadcasts';

import { createApp, nextTick, reactive, shallowRef } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { message } from 'ant-design-vue';
import { afterEach, expect, it, vi } from 'vitest';

import { createAccessMenus } from '#/router/access';
import { accessRoutes, routes } from '#/router/routes';

import {
  button,
  click,
  pendingRequest,
} from '../commerce/commerce-test-helpers';
import BroadcastPage from './index.vue';

const request = vi.hoisted(() => vi.fn());
const allowed = shallowRef(true);
const operator = reactive({ id: '7' });
const disabledModules = shallowRef<readonly string[]>([]);
const canViewNetwork = shallowRef(false);
const network = vi.hoisted(() => vi.fn());
vi.mock('#/api/runtime-status', () => ({ getRuntimeStatusApi: network }));
vi.mock('#/api/request', () => ({ requestClient: { instance: { request } } }));
vi.mock('#/locales', () => ({ $t: (key: string) => key }));
vi.mock('#/store', () => ({
  useAuthStore: () => ({
    can: (key: string) =>
      allowed.value &&
      (key === 'broadcasts.manage' ||
        (key === 'settings.manage' && canViewNetwork.value)),
    moduleEnabled: (key: string) => !disabledModules.value.includes(key),
    session: { user: operator },
  }),
}));

const path = '/admin/broadcasts';
const bot = {
  id: 101,
  name: '测试机器人',
  credential_configured: true,
  enabled: true,
  telegram_id: '9007199254740993',
};
const draft = { bot: bot.id, text: '第一行\n🌿 <b>纯文本</b>' };
const preview = {
  ...draft,
  bot_name: bot.name,
  telegram_bot_id: bot.telegram_id,
  confirmation: '同一份预览',
  total: 7,
};
const job = {
  ...draft,
  bot_name: bot.name,
  telegram_bot_id: bot.telegram_id,
  request_id: 'job1',
  total: 7,
  sent: 1,
  pending: 6,
  failed: 0,
  unknown: 0,
  cancelled: 0,
  cancelled_at: null,
  retry_at: null,
  sending: 0,
  created_at: '2026-12-17T12:30:00Z',
} satisfies Broadcast;

function cancelledBatch(batch: Broadcast): Broadcast {
  return {
    ...batch,
    cancelled_at: '2026-12-17T12:31:00Z',
    cancelled: batch.cancelled + batch.pending,
    pending: 0,
    retry_at: null,
  };
}

const page = (results: unknown[] = []) => ({
  data: { count: results.length, next: null, previous: null, results },
});
let dispose: (() => void) | undefined;

async function mount(id = '101') {
  // 页面单独挂载，只让内存路由维护查询参数，避免同时加载整套后台布局。
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path, name: 'TelegramBroadcasts', component: BroadcastPage },
      { path: '/admin/settings', component: { template: '<div />' } },
    ],
  });
  await router.push({ path, query: { bot: id } });
  const host = document.createElement('div');
  document.body.append(host);
  const app = createApp(BroadcastPage).use(router);
  app.mount(host);
  dispose = () => app.unmount();
  return router;
}

function editor() {
  return document.querySelector<HTMLTextAreaElement>('#broadcast-text');
}

async function flushLateResponse() {
  // 旧响应先经过请求适配器和页面回调，再等待 Vue 更新视图。
  await new Promise((resolve) => setTimeout(resolve, 0));
  await nextTick();
}

async function edit(value: string) {
  const area = await vi.waitFor(() => {
    const field = editor();
    if (!field) throw new Error('消息编辑器暂不可用');
    return field;
  });
  area.value = value;
  area.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
}

afterEach(() => {
  dispose?.();
  dispose = undefined;
  allowed.value = true;
  operator.id = '7';
  disabledModules.value = [];
  canViewNetwork.value = false;
  network.mockReset();
  request.mockReset();
  vi.restoreAllMocks();
  message.destroy();
  document.body.replaceChildren();
});

it('有群发权限才可核对暂停队列，未授权不读取记录', async () => {
  const router = createRouter({ history: createMemoryHistory(), routes });
  const menus = (keys: string[], modules: string[] = []) =>
    createAccessMenus(accessRoutes, router, keys, modules).flatMap(
      (item) => item.children?.map((child) => child.path) ?? [],
    );
  expect(menus(['bots.read'])).not.toContain(path);
  expect(menus(['broadcasts.manage'])).toContain(path);
  expect(menus(['broadcasts.manage'], ['broadcasts'])).toContain(path);
  expect(router.resolve(path).meta).toMatchObject({
    authority: ['broadcasts.manage'],
  });
  allowed.value = false;
  await mount();
  expect(request).not.toHaveBeenCalled();
  expect(editor()).toBeNull();
});

it.each([
  ['两项均开启', [], true],
  ['仅暂停机器人投递', ['telegram'], false],
  ['仅暂停群发', ['broadcasts'], false],
  ['两项均暂停', ['telegram', 'broadcasts'], false],
] as const)(
  '%s时按模块状态显示编辑器并选择历史或待发队列',
  async (_, disabled, canEdit) => {
    disabledModules.value = disabled;
    request
      .mockResolvedValueOnce({ data: bot })
      .mockResolvedValueOnce(page([job]));
    await mount();
    await vi.waitFor(() => expect(button('取消剩余')).toBeDefined());
    expect(Boolean(editor())).toBe(canEdit);
    expect(Boolean(button('预览群发'))).toBe(canEdit);
    expect(document.body.textContent).toContain(
      canEdit ? '发送记录' : '可取消的群发',
    );
    expect(request.mock.calls.map(([config]) => config.url)).toEqual([
      '/bots/101/',
      canEdit ? '/broadcasts/' : '/broadcasts/pending/',
    ]);
    expect(request.mock.calls[1]?.[0].params.bot).toBe(bot.id);
  },
);

it('暂停后只读取待发群发，取消无需恢复投递，也不发起预览', async () => {
  const success = vi.spyOn(message, 'success');
  disabledModules.value = ['telegram', 'broadcasts'];
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([job]))
    .mockResolvedValueOnce({ data: cancelledBatch(job) })
    .mockResolvedValueOnce(page());
  await mount();
  await vi.waitFor(() => expect(button('取消剩余')).toBeDefined());
  expect(editor()).toBeNull();
  expect(button('预览群发')).toBeUndefined();
  expect(document.body.textContent).toContain('群发已暂停');
  await click('取消剩余');
  await click('确认取消');
  await vi.waitFor(() => expect(button('取消剩余')).toBeUndefined());
  expect(success).toHaveBeenCalledExactlyOnceWith('已取消剩余发送。');
  expect(request.mock.calls.map(([config]) => config.url)).toEqual([
    '/bots/101/',
    '/broadcasts/pending/',
    '/broadcasts/job1/cancel/',
    '/broadcasts/pending/',
  ]);
  expect(request.mock.calls[2]?.[0].data).toEqual({ bot: 101 });
  expect(network).not.toHaveBeenCalled();
});

it('暂停期间确认取消前已全部送达，提示无需取消并刷新待发队列', async () => {
  const success = vi.spyOn(message, 'success');
  disabledModules.value = ['telegram', 'broadcasts'];
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([job]))
    .mockResolvedValueOnce({ data: { ...job, pending: 0, sent: job.total } })
    .mockResolvedValueOnce(page());
  await mount();
  await click('取消剩余');
  await click('确认取消');
  await vi.waitFor(() => expect(button('取消剩余')).toBeUndefined());
  expect(success).toHaveBeenCalledExactlyOnceWith('任务已结束，无需取消。');
  expect(request.mock.calls[2]?.[0]).toMatchObject({
    url: '/broadcasts/job1/cancel/',
    method: 'POST',
    data: { bot: job.bot },
  });
  expect(request.mock.calls[3]?.[0].url).toBe('/broadcasts/pending/');
});

it('只剩在途请求时允许停止重试，提示消息仍可能送达', async () => {
  const success = vi.spyOn(message, 'success');
  disabledModules.value = ['telegram', 'broadcasts'];
  const sending = { ...job, pending: 0, sending: 1, sent: 6 };
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([sending]))
    .mockResolvedValueOnce({ data: cancelledBatch(sending) })
    .mockResolvedValueOnce(page());
  await mount();
  await vi.waitFor(() => expect(button('停止重试')).toBeDefined());
  expect(button('取消剩余')).toBeUndefined();
  await click('停止重试');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('已发出的请求仍可能送达'),
  );
  await click('确认停止');
  await vi.waitFor(() => expect(button('停止重试')).toBeUndefined());
  expect(success).toHaveBeenCalledExactlyOnceWith(
    '已停止后续重试，已发出的请求仍可能送达。',
  );
  expect(request.mock.calls.map(([config]) => config.url)).toEqual([
    '/bots/101/',
    '/broadcasts/pending/',
    '/broadcasts/job1/cancel/',
    '/broadcasts/pending/',
  ]);
  expect(request.mock.calls[2]?.[0].data).toEqual({ bot: 101 });
  expect(network).not.toHaveBeenCalled();
});

it('混合批次取消后优先显示已停止重试，在途请求结束后才显示已取消', async () => {
  const mixed = { ...job, pending: 5, sending: 1 };
  const stopped = cancelledBatch(mixed);
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([mixed]))
    .mockResolvedValueOnce({ data: stopped })
    .mockResolvedValueOnce(page([stopped]))
    .mockResolvedValueOnce(page([{ ...stopped, sending: 0, sent: 2 }]));
  await mount();
  await click('取消剩余');
  await click('确认取消');
  const status = () => document.querySelector('tbody .ant-tag')?.textContent;
  await vi.waitFor(() => expect(status()).toBe('已停止重试'));
  expect(button('停止重试')).toBeUndefined();
  expect(button('取消剩余')).toBeUndefined();
  await click('刷新记录');
  await vi.waitFor(() => expect(status()).toBe('已取消'));
});

it('取消末页最后一个批次后保留机器人和暂停范围，自动回到有效队列', async () => {
  const success = vi.spyOn(message, 'success');
  disabledModules.value = ['telegram', 'broadcasts'];
  const first = Array.from({ length: 20 }, (_, i) => ({
    ...job,
    request_id: `batch-${i}`,
    text: `剩余批次 ${i}`,
  }));
  const last = { ...job, text: '末页唯一一条' };
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce({ data: { ...page(first).data, count: 21 } })
    .mockResolvedValueOnce({ data: { ...page([last]).data, count: 21 } })
    .mockResolvedValueOnce({ data: cancelledBatch(last) })
    .mockRejectedValueOnce({ isAxiosError: true, response: { status: 404 } })
    .mockResolvedValueOnce(page(first));
  await mount();
  const rows = () => document.querySelector('tbody')?.textContent;
  await vi.waitFor(() => expect(rows()).toContain('剩余批次 0'));
  const secondPage = document.querySelector<HTMLElement>(
    '.ant-pagination-item-2',
  );
  if (!secondPage) throw new Error('待发队列未显示第二页');
  secondPage.click();
  await vi.waitFor(() => expect(rows()).toContain(last.text));
  await click('取消剩余');
  await click('确认取消');
  await vi.waitFor(() => expect(rows()).toContain('剩余批次 0'));
  expect(success).toHaveBeenCalledExactlyOnceWith('已取消剩余发送。');
  expect(request.mock.calls.slice(-2).map(([config]) => config.params)).toEqual(
    [
      { bot: bot.id, page: 2, page_size: 20 },
      { bot: bot.id, page: 1, page_size: 20 },
    ],
  );
  expect(request.mock.calls.map(([config]) => config.url)).toEqual([
    '/bots/101/',
    '/broadcasts/pending/',
    '/broadcasts/pending/',
    '/broadcasts/job1/cancel/',
    '/broadcasts/pending/',
    '/broadcasts/pending/',
  ]);
  expect(document.querySelector('.ant-pagination-item-2')).toBeNull();
});

it.each([
  ['暂停', true, false],
  ['恢复投递', false, false],
  ['暂停后取消失败', true, true],
] as const)(
  '取消请求未完成时%s，保持禁用并在回执后刷新当前列表',
  async (_, paused, failed) => {
    const success = vi.spyOn(message, 'success');
    const cancel = pendingRequest<{ data: Broadcast }>();
    const refreshed = pendingRequest<ReturnType<typeof page>>();
    const url = paused ? '/broadcasts/pending/' : '/broadcasts/';
    disabledModules.value = paused ? [] : ['broadcasts'];
    request
      .mockResolvedValueOnce({ data: bot })
      .mockResolvedValueOnce(page([job]))
      .mockReturnValueOnce(cancel.promise)
      .mockResolvedValueOnce(page([job]))
      .mockReturnValueOnce(refreshed.promise);
    await mount();
    await click('取消剩余');
    await click('确认取消');
    disabledModules.value = paused ? ['broadcasts'] : [];
    await vi.waitFor(() => expect(request.mock.calls[3]?.[0].url).toBe(url));
    await flushLateResponse();
    expect(button('取消剩余')?.disabled).toBe(true);

    if (failed) cancel.reject(new Error('连接中断'));
    else cancel.resolve({ data: cancelledBatch(job) });
    await vi.waitFor(() => expect(request.mock.calls[4]?.[0].url).toBe(url));
    expect(button('取消剩余')?.disabled).toBe(true);
    const cancelledRows = paused ? [] : [cancelledBatch(job)];
    refreshed.resolve(page(failed ? [job] : cancelledRows));
    await flushLateResponse();
    expect(request).toHaveBeenCalledTimes(5);
    if (failed) {
      expect(success).not.toHaveBeenCalled();
      expect(document.body.textContent).toContain('无法确认取消结果');
      expect(button('取消剩余')?.disabled).toBe(false);
    } else {
      expect(success).toHaveBeenCalledExactlyOnceWith('已取消剩余发送。');
      expect(button('取消剩余')).toBeUndefined();
      if (paused) expect(document.body.textContent).not.toContain('第一行');
      else
        expect(document.querySelector('tbody .ant-tag')?.textContent).toBe(
          '已取消',
        );
    }
  },
);

it('切换到待发队列时关闭未提交的确认框，清空旧行并从第一页重查', async () => {
  const pending = pendingRequest<ReturnType<typeof page>>();
  const first = Array.from({ length: 20 }, (_, index) => ({
    ...job,
    request_id: `early-${index}`,
  }));
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce({ data: { ...page(first).data, count: 21 } })
    .mockResolvedValueOnce({ data: { ...page([job]).data, count: 21 } })
    .mockReturnValueOnce(pending.promise);
  await mount();
  const second = await vi.waitFor(() => {
    const el = document.querySelector<HTMLElement>('.ant-pagination-item-2');
    if (!el) throw new Error('未显示第二页');
    return el;
  });
  second.click();
  await vi.waitFor(() =>
    expect(document.querySelectorAll('tbody tr[data-row-key]')).toHaveLength(1),
  );
  await click('取消剩余');
  await vi.waitFor(() => expect(button('确认取消')).toBeDefined());
  disabledModules.value = ['broadcasts'];
  await vi.waitFor(() => expect(button('确认取消')).toBeUndefined());
  expect(document.body.textContent).not.toContain('第一行');
  expect(request.mock.calls[3]?.[0]).toMatchObject({
    url: '/broadcasts/pending/',
    params: { bot: job.bot, page: 1, page_size: 20 },
  });
  pending.resolve(page([job]));
  await flushLateResponse();
  expect(button('确认取消')).toBeUndefined();
  expect(request).toHaveBeenCalledTimes(4);
});

it.each(['切换机器人', '切换操作者', '撤销权限'])(
  '%s后旧取消回执不提示也不刷新',
  async (change) => {
    const success = vi.spyOn(message, 'success');
    const cancel = pendingRequest<{ data: Broadcast }>();
    const switchingBot = change === '切换机器人';
    request
      .mockResolvedValueOnce({ data: bot })
      .mockResolvedValueOnce(page([job]))
      .mockReturnValueOnce(cancel.promise)
      .mockResolvedValueOnce({ data: switchingBot ? { ...bot, id: 4 } : bot })
      .mockResolvedValueOnce(page());
    const router = await mount();
    await click('取消剩余');
    await click('确认取消');
    if (switchingBot) await router.replace({ path, query: { bot: '4' } });
    else if (change === '切换操作者') operator.id = '8';
    else allowed.value = false;
    await vi.waitFor(() => expect(button('取消剩余')).toBeUndefined());
    cancel.resolve({ data: cancelledBatch(job) });
    await flushLateResponse();
    expect(success).not.toHaveBeenCalled();
    expect(request).toHaveBeenCalledTimes(allowed.value ? 5 : 3);
  },
);

it('暂停立即收起编辑器，旧历史请求即使晚到也不能写回待发队列', async () => {
  let complete!: (response: ReturnType<typeof page>) => void;
  request
    .mockResolvedValueOnce({ data: bot })
    .mockReturnValueOnce(new Promise((resolve) => (complete = resolve)))
    .mockResolvedValueOnce(page())
    .mockResolvedValueOnce(page());
  await mount();
  await edit(draft.text);
  expect(request.mock.calls[1]?.[0].url).toBe('/broadcasts/');
  disabledModules.value = ['broadcasts'];
  await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(3));
  expect(request.mock.calls[2]?.[0].url).toBe('/broadcasts/pending/');
  complete(page([job]));
  await flushLateResponse();
  expect(editor()).toBeNull();
  expect(document.body.textContent).not.toContain('第一行');
  expect(button('取消剩余')).toBeUndefined();
  disabledModules.value = [];
  await vi.waitFor(() => expect(editor()?.value).toBe(''));
  expect(request.mock.calls[3]?.[0].url).toBe('/broadcasts/');
});

it('精确选择第 101 台机器人，超时重试保留确认凭证，成功后刷新并取消剩余发送', async () => {
  const cancelled = cancelledBatch(job);
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page())
    .mockResolvedValueOnce({ data: preview })
    .mockRejectedValueOnce(new Error('连接中断'))
    .mockResolvedValueOnce({ data: job })
    .mockResolvedValueOnce(page([job]))
    .mockResolvedValueOnce({ data: cancelled })
    .mockResolvedValueOnce(page([cancelled]));
  await mount();
  await edit(' ');
  expect(button('预览群发')?.disabled).toBe(true);
  await edit('😀'.repeat(2048));
  expect(document.body.textContent).toContain('4096 / 4096');
  expect(button('预览群发')?.disabled).toBe(false);
  await edit('😀'.repeat(4096));
  expect(document.body.textContent).toContain('8192 / 4096');
  expect(button('预览群发')?.disabled).toBe(true);
  await edit(draft.text);
  expect(request.mock.calls[0]?.[0].url).toBe('/bots/101/');
  expect(request.mock.calls[1]?.[0].params.bot).toBe(101);
  await click('预览群发');
  await vi.waitFor(() =>
    expect(document.querySelector('.ant-modal')?.textContent).toContain(
      '7 位私聊用户',
    ),
  );
  expect(document.querySelector('.preview')?.textContent).toBe(draft.text);
  expect(document.querySelector('.preview b')).toBeNull();
  expect(request).toHaveBeenCalledTimes(3);
  expect(request.mock.calls[2]?.[0]).toMatchObject({
    url: '/broadcasts/preview/',
    data: draft,
  });
  await click('确认发送');
  await click('重试原请求');
  await vi.waitFor(() => expect(editor()?.value).toBe(''));
  for (const index of [3, 4]) {
    expect(request.mock.calls[index]?.[0]).toMatchObject({
      url: '/broadcasts/',
      method: 'POST',
      data: { ...draft, confirmation: preview.confirmation },
    });
  }
  await click('取消剩余');
  await click('确认取消');
  await vi.waitFor(() => expect(button('取消剩余')).toBeUndefined());
  expect(request.mock.calls[6]?.[0]).toMatchObject({
    url: '/broadcasts/job1/cancel/',
    method: 'POST',
    data: { bot: 101 },
  });
  expect(document.querySelector('tbody')?.textContent).toContain('已取消');
});

it('投递任务未就绪时保留正文和取消入口，恢复后允许重新预览', async () => {
  canViewNetwork.value = true;
  network.mockResolvedValue({ broadcast_ready: false });
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page([job]));
  await mount();
  await edit(draft.text);
  await vi.waitFor(() => expect(button('预览群发')?.disabled).toBe(true));
  expect(button('取消剩余')).toBeDefined();
  expect(document.body.textContent).toContain('消息投递未就绪');
  expect(
    document.querySelector('a[href="/admin/settings?tab=network"]'),
  ).toBeNull();
  expect(request).toHaveBeenCalledTimes(2);
  network.mockResolvedValue({ broadcast_ready: true });
  await click('刷新运行状态');
  await vi.waitFor(() => expect(button('预览群发')?.disabled).toBe(false));
  expect(editor()?.value).toBe(draft.text);
});

it('修改正文后忽略迟到的预览，零人和名单变化均保留草稿', async () => {
  let resolve!: (response: unknown) => void;
  request
    .mockResolvedValueOnce({ data: bot })
    .mockResolvedValueOnce(page())
    .mockReturnValueOnce(
      new Promise((accept) => {
        resolve = accept;
      }),
    )
    .mockResolvedValueOnce({
      data: { ...preview, total: 0, confirmation: null },
    })
    .mockResolvedValueOnce({ data: preview })
    .mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 409, data: { detail: '名单已变化，请重新预览。' } },
    });
  await mount();
  await edit('原草稿');
  await click('预览群发');
  await edit(draft.text);
  resolve({ data: { ...preview, text: '原草稿' } });
  await flushLateResponse();
  expect(button('确认发送')).toBeUndefined();
  await click('预览群发');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('暂无可确认的私聊用户'),
  );
  await click('预览群发');
  await click('确认发送');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('名单已变化'),
  );
  expect(editor()?.value).toBe(draft.text);
});

it('切换机器人后旧响应不能覆盖新选择，无效链接不能回落到其他机器人', async () => {
  let resolve!: (response: unknown) => void;
  request
    .mockReturnValueOnce(
      new Promise((accept) => {
        resolve = accept;
      }),
    )
    .mockResolvedValueOnce({
      data: { ...bot, id: 4, name: '目标机器人', enabled: false },
    })
    .mockResolvedValueOnce(page());
  const router = await mount();
  await router.replace({ path, query: { bot: '4' } });
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('请先启用机器人'),
  );
  resolve({ data: bot });
  await flushLateResponse();
  expect(editor()).toBeNull();
  expect(request.mock.calls[2]?.[0].params.bot).toBe(4);
  await router.replace({ path, query: { bot: 'bad' } });
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('机器人不存在'),
  );
  expect(request).toHaveBeenCalledTimes(3);
});

it('历史读取失败可单独刷新，撤销权限会清空草稿和列表', async () => {
  request
    .mockResolvedValueOnce({ data: bot })
    .mockRejectedValueOnce(new Error('原始请求信息'))
    .mockResolvedValueOnce(page([job]));
  await mount();
  await edit('未提交草稿');
  await vi.waitFor(() =>
    expect(document.body.textContent).toContain('无法获取发送记录'),
  );
  await click('刷新记录');
  await vi.waitFor(() =>
    expect(document.querySelector('tbody')?.textContent).toContain('发送中'),
  );
  expect(editor()?.value).toBe('未提交草稿');
  allowed.value = false;
  await nextTick();
  expect(editor()).toBeNull();
  expect(document.body.textContent).not.toContain(job.text);
});
