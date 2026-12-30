import type {
  getButtonPresetsApi,
  TelegramBot,
  TelegramBotButton,
  TelegramBotButtonPayload,
} from '#/api/telegram-bots';

import { nextTick } from 'vue';
import { createMemoryHistory, createRouter } from 'vue-router';

import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';

import { BotApiError } from '#/api/bot-api-error';

import { createPageTestApp } from '../page-test-helpers';
import * as lists from '../use-latest-list';
import ButtonSettings from './index.vue';

const api = vi.hoisted(() => ({
  createButtonPresetApi: vi.fn(),
  createTelegramBotButtonApi: vi.fn(),
  deleteTelegramBotButtonApi: vi.fn(),
  getButtonPresetsApi: vi.fn<typeof getButtonPresetsApi>(async () => page([])),
  getTelegramBotApi: vi.fn(),
  getTelegramButtonPresetsApi: vi.fn(async () => ({})),
  getTelegramBotButtonsApi: vi.fn(),
  getTelegramBotsApi: vi.fn(),
  updateTelegramBotApi: vi.fn(),
  updateTelegramBotButtonApi: vi.fn(),
}));
const can = vi.hoisted(() => vi.fn((_permission: string) => true));
const moduleEnabled = vi.hoisted(() => vi.fn((_key: string) => true));
vi.mock('#/api/telegram-bots', () => api);
vi.mock('#/store', () => ({ useAuthStore: () => ({ can, moduleEnabled }) }));

let unmount: (() => void) | undefined;

afterEach(() => {
  unmount?.();
  unmount = undefined;
  document.body.replaceChildren();
  vi.resetAllMocks();
});

function page<T>(results: T[]) {
  return { count: results.length, next: null, previous: null, results };
}

async function mountSettings(bot?: number) {
  const path = '/admin/telegram-buttons';
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ component: ButtonSettings, name: 'TelegramBotButtons', path }],
  });
  await router.push({ path, query: bot === undefined ? {} : { bot } });
  const host = document.createElement('div');
  document.body.append(host);
  // 保留真实表单、选择器和弹窗交互，避免在模拟 DOM 中为每次更新重新匹配整套样式。
  const app = createPageTestApp(ButtonSettings).use(router);
  app.mount(host);
  unmount = () => app.unmount();
  return router;
}

function pendingSave<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((accept) => {
    resolve = accept;
  });
  return { promise, resolve };
}

function button(name: string, scope: ParentNode = document) {
  const result = [...scope.querySelectorAll('button')].find(
    (item) => item.textContent?.replaceAll(/\s+/gu, '') === name,
  );
  if (!result) throw new Error(`找不到按钮 ${name}`);
  return result;
}

function visibilitySwitch(label: string) {
  const result = document.querySelector<HTMLButtonElement>(
    `button[role="switch"][aria-label="${label}"]`,
  );
  if (!result) throw new Error(`找不到开关 ${label}`);
  return result;
}

function visibilityChecked(label: string) {
  return visibilitySwitch(label).getAttribute('aria-checked');
}

const visibilityBot: Pick<
  TelegramBot,
  'id' | 'inline_buttons_visible' | 'name' | 'reply_keyboard_visible'
> = {
  id: 19,
  inline_buttons_visible: true,
  name: '测试机器人',
  reply_keyboard_visible: true,
};

const keyboardButton: TelegramBotButton = {
  bot: visibilityBot.id,
  bot_name: visibilityBot.name,
  created_at: '',
  enabled: true,
  id: 23,
  placement: 'keyboard',
  position: 1,
  row: 1,
  text: '打开帮助',
  updated_at: '2026-12-13T11:55:22.012345+08:00',
  url: 'https://example.com/help',
};

const originalVersion = {
  bot: keyboardButton.bot,
  expected_updated_at: keyboardButton.updated_at,
};

const helpPreset = {
  bot: visibilityBot.id,
  callback_text: '查看帮助文档',
  id: 80,
  text: '帮助中心',
  url: 'https://example.com/help',
};

const idModules = [
  { hint: '自己的 Telegram 用户 ID', label: '查询用户 ID', module: 'user_id' },
  { hint: '当前群组的 ID', label: '查询群组 ID', module: 'group_id' },
  { hint: '转发带来源的频道消息', label: '查询频道 ID', module: 'channel_id' },
] as const;

function field(labelText: string) {
  const label = [...document.querySelectorAll('label')].find(
    (item) => item.textContent?.trim() === labelText,
  );
  const result = label?.closest('.ant-form-item');
  if (!result) throw new Error(`找不到表单项 ${labelText}`);
  return result;
}

function openSelect(label: string) {
  const trigger = field(label).querySelector('.ant-select-selector');
  if (!trigger) throw new Error(`找不到选择器 ${label}`);
  trigger.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
}

async function chooseOption(label: string, name: string) {
  openSelect(label);
  await nextTick();
  await clickOption(name);
}

async function clickOption(name: string) {
  const option = await vi.waitFor(() => {
    const result = [
      ...document.querySelectorAll<HTMLElement>('.ant-select-item-option'),
    ].find((item) => item.textContent?.trim() === name);
    if (!result) throw new Error(`找不到选项 ${name}`);
    return result;
  });
  option.click();
  await nextTick();
}

async function enterText(labelText: string, value: string) {
  const input = field(labelText).querySelector<
    HTMLInputElement | HTMLTextAreaElement
  >('input, textarea');
  if (!input) throw new Error(`找不到输入框 ${labelText}`);
  input.value = value;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
}

describe('Telegram 按钮显示位置', () => {
  it('停用克隆和地址监控会隐藏新增入口，已存配置仍可识别', async () => {
    moduleEnabled.mockImplementation((key) => !['clone', 'tron'].includes(key));
    api.getTelegramBotApi.mockResolvedValue({
      ...visibilityBot,
      clone_enabled: true,
    });
    api.getTelegramBotButtonsApi.mockResolvedValue(
      page([
        {
          ...keyboardButton,
          module: 'clone',
          text: '原克隆按钮',
          url: '',
        },
      ]),
    );
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => {
      const list = document.querySelector('tbody')?.textContent;
      expect(list).toContain('原克隆按钮');
      expect(list).toContain('模块停用');
      expect(document.body.textContent).not.toContain('添加克隆键盘');
    });
    button('新增按钮').click();
    await vi.waitFor(() => expect(field('按钮类型')).toBeTruthy());
    openSelect('按钮类型');
    await vi.waitFor(() => {
      const options = [
        ...document.querySelectorAll('.ant-select-item-option'),
      ].map((option) => option.textContent?.trim());
      expect(options).toContain('Bark 通知');
      expect(options).toContain('888价格监听');
      expect(options).not.toContain('地址监控');
      expect(options).not.toContain('机器人克隆');
    });
  });

  it(
    '新增底部键盘项并显示保存错误，重新编辑时读取已存位置',
    { timeout: 45_000 },
    async () => {
      const duplicateError = '该机器人已启用相同文字的底部键盘按钮。';
      let saved: TelegramBotButton | undefined;
      api.getTelegramBotsApi.mockResolvedValue(
        page([{ id: 19, name: '测试机器人' }]),
      );
      api.getTelegramBotButtonsApi.mockImplementation(() =>
        Promise.resolve(page(saved ? [saved] : [])),
      );
      api.createTelegramBotButtonApi.mockRejectedValueOnce(
        new BotApiError(400, duplicateError),
      );
      api.createTelegramBotButtonApi.mockImplementation(
        (payload: TelegramBotButtonPayload) => {
          saved = {
            ...payload,
            bot_name: '测试机器人',
            created_at: '',
            id: 1,
            updated_at: keyboardButton.updated_at,
          };
          return Promise.resolve(saved);
        },
      );
      api.updateTelegramBotButtonApi.mockResolvedValue({});
      await mountSettings();

      await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
      button('新增按钮').click();
      await vi.waitFor(() =>
        expect(field('显示位置').textContent).toContain('消息按钮'),
      );
      expect(document.querySelector('[role="dialog"] textarea')).toBeNull();
      await chooseOption('显示位置', '底部键盘');
      expect(field('链接').textContent).toContain('机器人会回复此链接');
      await enterText('回调文案', '帮助文档\n{content}');

      await enterText('按钮文字', '帮助');
      await enterText('链接', 'https://example.com/help');
      button('保存').click();
      await vi.waitFor(() =>
        expect(document.body.textContent).toContain(duplicateError),
      );
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledWith(
        expect.objectContaining({
          bot: 19,
          callback_text: '帮助文档\n{content}',
          parent: null,
          placement: 'keyboard',
          text: '帮助',
        }),
      );

      await enterText('按钮文字', '帮助中心');
      button('保存').click();
      await vi.waitFor(() =>
        expect(document.querySelector('tbody')?.textContent).toContain(
          '底部键盘',
        ),
      );
      button('编辑').click();
      await vi.waitFor(() =>
        expect(field('显示位置').textContent).toContain('底部键盘'),
      );
      expect(field('回调文案').querySelector('textarea')?.value).toBe(
        '帮助文档\n{content}',
      );
      await chooseOption('显示位置', '消息按钮');
      expect(document.querySelector('[role="dialog"] textarea')).toBeNull();
      button('保存').click();
      await vi.waitFor(() =>
        expect(api.updateTelegramBotButtonApi).toHaveBeenCalledWith(
          1,
          expect.objectContaining({
            callback_text: '',
            placement: 'inline',
            text: '帮助中心',
          }),
          originalVersion,
        ),
      );
    },
  );

  it.each([
    ...idModules,
    { hint: '开启转账监听', label: '转账监听', module: 'tron_transfer' },
    { hint: '开启资源监听', label: '资源监听', module: 'tron_resource' },
    { hint: '不会创建监听', label: 'gram地址监听', module: 'tron_gram' },
    {
      hint: 'TON、美元到价提醒',
      label: '888价格监听',
      module: 'tron_price_888',
    },
    { hint: '+888', label: '地板价', module: 'price_888_floor' },
    { hint: '+888', label: '汇率', module: 'price_888_rate' },
    { hint: '+888', label: '我的监控', module: 'price_888_mine' },
    { hint: '提醒阈值', label: '监听阈值设置', module: 'tron_threshold' },
    { hint: '管理已监听地址', label: '地址管理', module: 'tron_addresses' },
    { hint: '/bark', label: 'Bark 通知', module: 'tron_bark' },
    {
      hint: '买入和卖出 USDT 的人民币场外参考价',
      label: '实时 U 价',
      module: 'usdt_price',
    },
    {
      hint: '我的钱包、充值、余额明细或我的订单',
      label: '个人中心',
      module: 'profile',
    },
    { hint: '逐项关闭提醒', label: '通知管理', module: 'notifications' },
    { hint: '人工审核通过后入账', label: '充值', module: 'recharge' },
    { hint: '充值入账和订单扣款', label: '余额明细', module: 'balance' },
    { hint: '订单金额和交付状态', label: '我的订单', module: 'orders' },
    { hint: '查看储值、下单与查询订单', label: '商城', module: 'shop' },
  ])(
    '配置 $label 模块时使用默认按键文字并清空链接',
    async ({ hint, label, module }) => {
      api.getTelegramBotApi.mockResolvedValue(visibilityBot);
      api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
      api.createTelegramBotButtonApi.mockResolvedValue({});
      await mountSettings(19);

      await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
      button('新增按钮').click();
      await vi.waitFor(() =>
        expect(field('按钮类型').textContent).toContain('自定义链接'),
      );
      await enterText('链接', 'https://example.com/help');
      await chooseOption('按钮类型', label);
      await chooseOption('显示位置', '底部键盘');
      expect(document.body.textContent).toContain(hint);
      button('保存').click();

      await vi.waitFor(() =>
        expect(api.createTelegramBotButtonApi).toHaveBeenCalledWith(
          expect.objectContaining({
            bot: 19,
            module,
            placement: 'keyboard',
            text: label,
            url: '',
          }),
        ),
      );
    },
  );
});

describe('Telegram 按钮显示开关', () => {
  it('独立保存显示开关，失败时保留已保存的状态', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    api.updateTelegramBotApi
      .mockResolvedValueOnce({
        ...visibilityBot,
        reply_keyboard_visible: false,
      })
      .mockRejectedValueOnce(new Error('保存失败'))
      .mockResolvedValueOnce({
        ...visibilityBot,
        inline_buttons_visible: false,
        reply_keyboard_visible: false,
      });
    await mountSettings(19);

    const keyboardLabel = '显示底部键盘';
    const inlineLabel = '显示消息按钮';
    await vi.waitFor(() =>
      expect(visibilityChecked(keyboardLabel)).toBe('true'),
    );
    visibilitySwitch(keyboardLabel).click();
    await vi.waitFor(() =>
      expect(visibilityChecked(keyboardLabel)).toBe('false'),
    );
    expect(api.updateTelegramBotApi).toHaveBeenNthCalledWith(1, 19, {
      reply_keyboard_visible: false,
    });
    expect(visibilityChecked(inlineLabel)).toBe('true');

    visibilitySwitch(inlineLabel).click();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('保存显示设置失败，请重试。'),
    );
    expect(visibilityChecked(inlineLabel)).toBe('true');
    expect(api.updateTelegramBotApi).toHaveBeenNthCalledWith(2, 19, {
      inline_buttons_visible: false,
    });

    visibilitySwitch(inlineLabel).click();
    await vi.waitFor(() =>
      expect(visibilityChecked(inlineLabel)).toBe('false'),
    );
    expect(document.body.textContent).not.toContain('保存显示设置失败');
  });

  it('切换机器人时使开关跟随已核实的机器人和各自的保存结果', async () => {
    const otherBot = {
      ...visibilityBot,
      id: 20,
      inline_buttons_visible: false,
    };
    const operation = pendingSave<typeof visibilityBot>();
    api.getTelegramBotApi.mockImplementation((id: number) =>
      Promise.resolve(id === 19 ? visibilityBot : otherBot),
    );
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    api.updateTelegramBotApi.mockReturnValue(operation.promise);
    const router = await mountSettings(19);
    const keyboardLabel = '显示底部键盘';
    const inlineLabel = '显示消息按钮';

    await vi.waitFor(() => expect(visibilityChecked(inlineLabel)).toBe('true'));
    visibilitySwitch(keyboardLabel).click();
    await router.replace({ query: { bot: '20' } });
    await vi.waitFor(() =>
      expect(visibilityChecked(inlineLabel)).toBe('false'),
    );
    expect(visibilityChecked(keyboardLabel)).toBe('true');

    await router.replace({ query: { bot: '19' } });
    await vi.waitFor(() =>
      expect(api.getTelegramBotApi).toHaveBeenCalledTimes(3),
    );
    operation.resolve({ ...visibilityBot, reply_keyboard_visible: false });
    await vi.waitFor(() =>
      expect(visibilityChecked(keyboardLabel)).toBe('false'),
    );
    expect(visibilityChecked(inlineLabel)).toBe('true');
  });

  it('无效的机器人链接无法修改显示开关', async () => {
    api.getTelegramBotApi.mockRejectedValue({ status: 404 });
    await mountSettings(19);

    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('链接指定的机器人不存在'),
    );
    expect(document.querySelector('[role="switch"]')).toBeNull();
    expect(api.getTelegramBotButtonsApi).not.toHaveBeenCalled();
  });
});

describe('Telegram 按钮回调文案', () => {
  it.each([
    ...idModules,
    { hint: '/uprice', label: '实时 U 价', module: 'usdt_price' as const },
    {
      hint: '/notifications',
      label: '通知管理',
      module: 'notifications' as const,
    },
  ])('编辑 $label 时保留动态文案', async ({ hint, label, module }) => {
    const queryButton: TelegramBotButton = {
      ...keyboardButton,
      module,
      placement: 'inline',
      text: '立即查询',
      url: '',
    };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([queryButton]));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);

    await vi.waitFor(() =>
      expect(document.querySelector('tbody')?.textContent).toContain(label),
    );
    button('编辑').click();
    await vi.waitFor(() =>
      expect(field('按钮类型').textContent).toContain(hint),
    );
    expect(field('回调文案').textContent).toContain('文案显示在模块内容前');
    const copy = '查询结果\n{content}';
    await enterText('回调文案', copy);
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledWith(
        queryButton.id,
        expect.objectContaining({
          callback_text: copy,
          module,
          placement: 'inline',
          submenu: {},
          text: '立即查询',
          url: '',
        }),
        originalVersion,
      ),
    );
  });

  it('在编辑中分别修改名称与回调文案，保存失败后保留输入并可重试', async () => {
    const record: TelegramBotButton = {
      ...keyboardButton,
      callback_text: '请选择要查看的地址。',
      module: 'tron_monitor',
      placement: 'inline',
      url: '',
    };
    const copy = '🔔 地址监听\n请选择功能。';
    const error = '回调文案过长。';
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([record]));
    api.updateTelegramBotButtonApi
      .mockRejectedValueOnce(new BotApiError(400, error))
      .mockResolvedValueOnce({ ...record, callback_text: copy });

    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    expect(document.querySelector('tbody')?.textContent).not.toContain(
      '编辑文案',
    );
    button('编辑').click();
    await vi.waitFor(() =>
      expect(field('回调文案').querySelector('textarea')?.value).toBe(
        record.callback_text,
      ),
    );
    expect(field('按钮文字').querySelector('input')?.value).toBe(record.text);
    await enterText('回调文案', copy);
    button('保存').click();
    await vi.waitFor(() => expect(document.body.textContent).toContain(error));
    expect(field('回调文案').querySelector('textarea')?.value).toBe(copy);
    expect(api.updateTelegramBotButtonApi).toHaveBeenNthCalledWith(
      1,
      record.id,
      expect.objectContaining({ callback_text: copy, text: record.text }),
      originalVersion,
    );
    await enterText('按钮文字', '地址管理');
    await enterText('回调文案', '  ');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenNthCalledWith(
        2,
        record.id,
        expect.objectContaining({ callback_text: '', text: '地址管理' }),
        originalVersion,
      ),
    );
  });

  it('不允许重复插入默认正文，新建时不会带入上一次的回调文案', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(
      page([{ ...keyboardButton, callback_text: '旧回复' }]),
    );
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    await vi.waitFor(() => expect(field('回调文案')).toBeDefined());
    await enterText('回调文案', '{content}\n{content}');
    button('保存').click();
    await vi.waitFor(() =>
      expect(field('回调文案').textContent).toContain('只能使用一次'),
    );
    expect(api.updateTelegramBotButtonApi).not.toHaveBeenCalled();
    document.querySelector<HTMLButtonElement>('.ant-modal-close')?.click();
    await nextTick();
    button('新增按钮').click();
    await vi.waitFor(() =>
      expect(field('显示位置').textContent).toContain('消息按钮'),
    );
    await chooseOption('按钮类型', '地址监控');
    expect(field('回调文案').querySelector('textarea')?.value).toBe('');
  });

  it('清空按钮文字后使用默认名称并保留回调文案', async () => {
    const moduleButton: TelegramBotButton = {
      ...keyboardButton,
      module: 'tron_monitor',
      text: '自定义监听入口',
      callback_text: '监听入口回复',
      url: '',
    };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([moduleButton]));
    api.updateTelegramBotButtonApi.mockResolvedValue({
      ...moduleButton,
      text: '地址监控',
    });
    await mountSettings(visibilityBot.id);

    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    await vi.waitFor(() =>
      expect(field('按钮文字').querySelector('input')?.value).toBe(
        moduleButton.text,
      ),
    );
    await enterText('按钮文字', '');
    button('保存').click();

    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledWith(
        moduleButton.id,
        expect.objectContaining({
          text: '地址监控',
          callback_text: '监听入口回复',
        }),
        originalVersion,
      ),
    );
  });

  it('未获按钮管理权限时不显示编辑或添加预设入口', async () => {
    can.mockImplementation((permission) => permission !== 'buttons.manage');
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([keyboardButton]));
    await mountSettings(visibilityBot.id);

    await vi.waitFor(() =>
      expect(document.querySelector('tbody')?.textContent).toContain(
        keyboardButton.text,
      ),
    );
    expect(document.querySelector('tbody')?.textContent).not.toContain('编辑');
    expect(document.body.textContent).not.toContain('添加预设入口');
    expect(api.updateTelegramBotButtonApi).not.toHaveBeenCalled();
  });

  it('保存期间切换机器人，旧请求仍绑定原按钮且不刷新新列表', async () => {
    const otherBot = { ...visibilityBot, id: 20, name: '另一个机器人' };
    const otherButton = {
      ...keyboardButton,
      bot: otherBot.id,
      bot_name: otherBot.name,
      id: 31,
      text: '联系我们',
    };
    const operation = pendingSave<TelegramBotButton>();
    api.getTelegramBotApi.mockImplementation((id: number) =>
      Promise.resolve(id === otherBot.id ? otherBot : visibilityBot),
    );
    api.getTelegramBotButtonsApi.mockImplementation(
      ({ bot }: { bot: number }) =>
        Promise.resolve(
          page([bot === otherBot.id ? otherButton : keyboardButton]),
        ),
    );
    api.updateTelegramBotButtonApi.mockReturnValue(operation.promise);
    const router = await mountSettings(visibilityBot.id);

    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    await vi.waitFor(() =>
      expect(field('按钮文字').querySelector('input')?.value).toBe(
        keyboardButton.text,
      ),
    );
    await enterText('按钮文字', '帮助中心');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledWith(
        keyboardButton.id,
        expect.objectContaining({ text: '帮助中心' }),
        originalVersion,
      ),
    );

    await router.replace({ query: { bot: String(otherBot.id) } });
    await vi.waitFor(() =>
      expect(document.querySelector('tbody')?.textContent).toContain(
        otherButton.text,
      ),
    );
    expect(button('编辑').disabled).toBe(true);
    expect(api.getTelegramBotButtonsApi).toHaveBeenCalledTimes(2);

    operation.resolve({ ...keyboardButton, text: '帮助中心' });
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    expect(api.getTelegramBotButtonsApi).toHaveBeenCalledTimes(2);
    expect(document.querySelector('tbody')?.textContent).toContain(
      otherButton.text,
    );
  });
});

describe('Telegram 按钮并发编辑', () => {
  it('主动移交时绑定原归属，版本冲突保留草稿并提示刷新', async () => {
    const target = { id: 20, name: '另一台机器人' };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotsApi.mockResolvedValue(page([target]));
    api.getTelegramBotButtonsApi.mockImplementation(
      async ({ bot }: { bot: number }) =>
        page(bot === target.id ? [] : [keyboardButton]),
    );
    api.updateTelegramBotButtonApi.mockRejectedValue(new BotApiError(409, ''));
    await mountSettings(visibilityBot.id);

    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    await vi.waitFor(() => expect(field('机器人')).toBeDefined());
    await chooseOption('机器人', `${target.name} #${target.id}`);
    await enterText('按钮文字', '新草稿');
    await enterText('回调文案', '回调草稿');
    button('保存').click();
    await vi.waitFor(() =>
      expect(
        document.querySelector('[role="dialog"] [role="alert"]')?.textContent,
      ).toContain('按钮配置已变更，请刷新列表后重试。'),
    );
    expect(field('按钮文字').querySelector('input')?.value).toBe('新草稿');
    expect(field('回调文案').querySelector('textarea')?.value).toBe('回调草稿');
    expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
      keyboardButton.id,
      expect.objectContaining({ bot: target.id, text: '新草稿' }),
      originalVersion,
    );
  });

  it('删除前核对原归属和版本，已移走的按钮提示刷新', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([keyboardButton]));
    api.deleteTelegramBotButtonApi.mockRejectedValue(new BotApiError(404, ''));
    await mountSettings(visibilityBot.id);

    await vi.waitFor(() => expect(button('删除').disabled).toBe(false));
    button('删除').click();
    const confirm = await vi.waitFor(() => {
      const result = document.querySelector<HTMLButtonElement>(
        '.ant-popconfirm .ant-btn-primary',
      );
      if (!result) throw new Error('找不到删除确认键');
      return result;
    });
    confirm.click();
    await vi.waitFor(() =>
      expect(document.querySelector('[role="alert"]')?.textContent).toContain(
        '刷新',
      ),
    );
    expect(api.deleteTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
      keyboardButton.id,
      originalVersion,
    );
  });
});

describe('Telegram 按钮列表恢复', () => {
  it('编辑后最后一页失效时保留搜索条件并重新显示有效页', async () => {
    const createList = vi.spyOn(lists, 'useLatestList');
    onTestFinished(() => createList.mockRestore());
    const first = [{ ...keyboardButton, id: 1, text: '帮助 1' }];
    const firstPage = { ...page(first), count: 2, next: '?page=2' };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi
      .mockResolvedValueOnce(page([]))
      .mockResolvedValueOnce(firstPage)
      .mockResolvedValueOnce({ ...page([keyboardButton]), count: 2 })
      .mockRejectedValueOnce(new BotApiError(404, '页码无效'))
      .mockResolvedValueOnce(page(first));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() =>
      expect(api.getTelegramBotButtonsApi).toHaveBeenCalledOnce(),
    );
    // 用真实列表和分页器，每页一条即可覆盖末页收缩，无需重复渲染整页操作菜单。
    expect(api.getTelegramBotButtonsApi).toHaveBeenCalledWith(
      expect.objectContaining({ page: 1, page_size: 20 }),
    );
    const [list] = createList.mock.results;
    if (list?.type !== 'return') throw new Error('按钮列表未创建');
    list.value.pagination.pageSize = 1;
    const input = document.querySelector<HTMLInputElement>(
      'input[aria-label="搜索按钮"]',
    );
    if (!input) throw new Error('找不到搜索框');
    input.value = '帮助';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();
    button('搜索').click();
    const nextPage = await vi.waitFor(() => {
      const result = document.querySelector<HTMLElement>(
        '.ant-pagination-item-2',
      );
      if (!result) throw new Error('找不到第二页');
      return result;
    });
    nextPage.click();
    await vi.waitFor(() =>
      expect(document.querySelector('tbody')?.textContent).toContain(
        keyboardButton.text,
      ),
    );
    button('编辑').click();
    await vi.waitFor(() => expect(field('按钮文字')).toBeDefined());
    await enterText('按钮文字', '客服');
    button('保存').click();
    await vi.waitFor(() =>
      expect(document.querySelector('tbody')?.textContent).toContain('帮助 1'),
    );
    expect(api.getTelegramBotButtonsApi).toHaveBeenCalledTimes(5);
    expect(api.getTelegramBotButtonsApi).toHaveBeenNthCalledWith(4, {
      bot: visibilityBot.id,
      page: 2,
      page_size: 1,
      search: '帮助',
    });
    expect(api.getTelegramBotButtonsApi).toHaveBeenLastCalledWith({
      bot: visibilityBot.id,
      page: 1,
      page_size: 1,
      search: '帮助',
    });
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });

  it('请求失败时展示错误，刷新成功后才显示正常空结果', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi
      .mockRejectedValueOnce(new BotApiError(503, '服务暂时不可用。'))
      .mockResolvedValueOnce(page([]));
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() =>
      expect(document.querySelector('[role="alert"]')?.textContent).toContain(
        '加载按钮列表失败',
      ),
    );
    expect(document.body.textContent).not.toContain('该机器人暂无按钮');
    button('刷新').click();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('该机器人暂无按钮'),
    );
    expect(document.querySelector('[role="alert"]')).toBeNull();
  });
});

describe('Telegram 自定义按钮预设', () => {
  async function openPresetForm() {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('添加预设入口').disabled).toBe(false));
    button('添加预设入口').click();
    await vi.waitFor(() => expect(field('按钮文字')).toBeDefined());
  }

  it('仅保存当前机器人的三个预设字段，新增时可立即搜索、套用和修改', async () => {
    const { id, ...draft } = helpPreset;
    const operation = pendingSave<typeof helpPreset>();
    api.createButtonPresetApi.mockReturnValue(operation.promise);
    api.createTelegramBotButtonApi.mockResolvedValue({});
    await openPresetForm();
    const labels = [
      ...document.querySelectorAll(
        '[role="dialog"] .ant-form-item-label label',
      ),
    ].map((label) => label.textContent?.trim());
    expect(labels).toEqual(['按钮文字', '回调文案', '链接']);
    await enterText('按钮文字', draft.text);
    await enterText('回调文案', draft.callback_text);
    await enterText('链接', draft.url);
    const save = button('保存');
    save.click();
    save.click();
    await vi.waitFor(() =>
      expect(api.createButtonPresetApi).toHaveBeenCalledExactlyOnceWith(draft),
    );
    operation.resolve(helpPreset);
    await vi.waitFor(() =>
      expect(document.querySelector('[role="dialog"]')).toBeNull(),
    );
    expect(api.createTelegramBotButtonApi).not.toHaveBeenCalled();
    expect(api.getTelegramBotButtonsApi).toHaveBeenCalledOnce();

    button('新增按钮').click();
    await vi.waitFor(() => expect(field('按钮类型')).toBeDefined());
    openSelect('按钮类型');
    await enterText('按钮类型', '帮助');
    await vi.waitFor(() =>
      expect(
        [...document.querySelectorAll('.ant-select-item-option')].map((item) =>
          item.textContent?.trim(),
        ),
      ).toEqual(['预设 · 帮助中心']),
    );
    await clickOption('预设 · 帮助中心');
    expect(field('按钮文字').querySelector('input')?.value).toBe(draft.text);
    expect(field('回调文案').querySelector('textarea')?.value).toBe(
      draft.callback_text,
    );
    expect(field('链接').querySelector('input')?.value).toBe(draft.url);
    await enterText('按钮文字', '新手帮助');
    await enterText('回调文案', '新手请查看以下说明');
    await enterText('链接', 'https://example.com/guide');
    await vi.waitFor(() => expect(button('保存').disabled).toBe(false));
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({
          bot: draft.bot,
          callback_text: '新手请查看以下说明',
          module: 'preset',
          parent: null,
          preset: id,
          text: '新手帮助',
          url: 'https://example.com/guide',
        }),
      ),
    );
    expect(api.createButtonPresetApi).toHaveBeenCalledOnce();
  });

  it('保存预设前拦截非 HTTP(S) 协议的链接', async () => {
    await openPresetForm();
    await enterText('按钮文字', '帮助');
    await enterText('链接', 'ftp://example.org/guide');
    button('保存').click();
    await vi.waitFor(() =>
      expect(field('链接').textContent).toContain(
        '请输入完整的 http 或 https 链接',
      ),
    );
    expect(api.createButtonPresetApi).not.toHaveBeenCalled();
  });

  it('预设仅按钮文字必填，保存失败保留输入并允许重试', async () => {
    const error = '此按钮文字已被使用。';
    const draft = {
      bot: visibilityBot.id,
      callback_text: '',
      text: '工具',
      url: '',
    };
    api.createButtonPresetApi
      .mockRejectedValueOnce(new BotApiError(400, error))
      .mockResolvedValueOnce({ ...draft, id: 81 });
    await openPresetForm();
    await enterText('按钮文字', '   ');
    button('保存').click();
    await vi.waitFor(() =>
      expect(
        field('按钮文字').querySelector('.ant-form-item-explain-error'),
      ).not.toBeNull(),
    );
    expect(api.createButtonPresetApi).not.toHaveBeenCalled();
    await enterText('按钮文字', '常用工具');
    button('保存').click();
    await vi.waitFor(() => expect(document.body.textContent).toContain(error));
    expect(field('按钮文字').querySelector('input')?.value).toBe('常用工具');
    await enterText('按钮文字', draft.text);
    button('保存').click();
    await vi.waitFor(() =>
      expect(document.querySelector('[role="dialog"]')).toBeNull(),
    );
    expect(api.createButtonPresetApi).toHaveBeenNthCalledWith(2, draft);
    expect(api.createTelegramBotButtonApi).not.toHaveBeenCalled();
  });

  it('编辑保留已放置的按钮内容，只有改选预设才填入新的默认值', async () => {
    const saved: TelegramBotButton = {
      ...keyboardButton,
      callback_text: '之前保存的回调',
      module: 'preset',
      preset: helpPreset.id,
      text: '自定义名称',
      url: 'https://example.com/original',
    };
    const other = {
      ...helpPreset,
      id: 82,
      callback_text: '',
      text: '常见问题',
      url: '',
    };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([saved]));
    api.getButtonPresetsApi
      .mockResolvedValueOnce({
        ...page([helpPreset]),
        count: 2,
        next: '?page=2',
      })
      .mockResolvedValueOnce({ ...page([other]), count: 2 });
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    await vi.waitFor(() =>
      expect(field('按钮类型').textContent).toContain('预设 · 帮助中心'),
    );
    expect(field('按钮文字').querySelector('input')?.value).toBe(saved.text);
    expect(field('回调文案').querySelector('textarea')?.value).toBe(
      saved.callback_text,
    );
    expect(field('链接').querySelector('input')?.value).toBe(saved.url);
    await chooseOption('按钮类型', '预设 · 常见问题');
    expect(field('按钮文字').querySelector('input')?.value).toBe(other.text);
    expect(field('回调文案').querySelector('textarea')?.value).toBe('');
    expect(field('链接').querySelector('input')?.value).toBe('');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        saved.id,
        expect.objectContaining({
          bot: other.bot,
          callback_text: '',
          module: 'preset',
          preset: other.id,
          text: other.text,
          url: '',
        }),
        originalVersion,
      ),
    );
  });

  it('切换表单机器人时仅展示目标预设，忽略迟到的原机器人响应', async () => {
    const otherBot = { id: 20, name: '另一台机器人' };
    const other = { ...helpPreset, bot: otherBot.id, id: 83, text: '使用指南' };
    const late = pendingSave<ReturnType<typeof page<typeof helpPreset>>>();
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotsApi.mockResolvedValue(page([otherBot]));
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    api.getButtonPresetsApi.mockImplementation(({ bot }) =>
      bot === visibilityBot.id ? late.promise : Promise.resolve(page([other])),
    );
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
    button('新增按钮').click();
    await vi.waitFor(() =>
      expect(api.getButtonPresetsApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: visibilityBot.id }),
      ),
    );
    await chooseOption('机器人', '另一台机器人 #20');
    await vi.waitFor(() =>
      expect(api.getButtonPresetsApi).toHaveBeenCalledWith(
        expect.objectContaining({ bot: otherBot.id }),
      ),
    );
    late.resolve(page([helpPreset]));
    await late.promise;
    await nextTick();
    openSelect('按钮类型');
    await clickOption('预设 · 使用指南');
    expect(document.body.textContent).not.toContain('预设 · 帮助中心');
    expect(field('按钮文字').querySelector('input')?.value).toBe(other.text);
  });

  it('加载预设失败可以重试，改用内置功能时清除预设引用和链接', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    api.getButtonPresetsApi
      .mockRejectedValueOnce(new Error('请求失败'))
      .mockResolvedValueOnce(page([helpPreset]));
    api.createTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
    button('新增按钮').click();
    await vi.waitFor(() =>
      expect(field('按钮类型').textContent).toContain('读取预设按钮失败'),
    );
    button('重新加载', field('按钮类型')).click();
    await chooseOption('按钮类型', '预设 · 帮助中心');
    await chooseOption('按钮类型', '通知管理');
    await vi.waitFor(() => expect(button('保存').disabled).toBe(false));
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({ module: 'notifications', url: '' }),
      ),
    );
    expect(
      api.createTelegramBotButtonApi.mock.calls[0]?.[0].preset,
    ).toBeUndefined();
  });
});

describe('Telegram 多级预设按钮与克隆键盘', () => {
  const transfer = { enabled: true, position: 1, row: 1, text: '转账监听' };
  const resource = { enabled: true, position: 2, row: 1, text: '资源监听' };
  const confirmation = { ...transfer, text: '确认克隆' };
  const monitor = { resource, transfer };
  const prices = {
    floor: { ...transfer, text: '📊 地板价' },
    rate: { ...resource, text: '💱 汇率' },
    mine: { ...transfer, row: 2, text: '📋 我的监控' },
  };
  const monitorWithPrices = {
    ...monitor,
    price_888: { ...resource, row: 2, text: '888价格监听' },
    'price_888.floor': prices.floor,
    'price_888.rate': prices.rate,
    'price_888.mine': prices.mine,
  };
  const fullKeyboard = Array.from({ length: 160 }, (_, index) => ({
    ...keyboardButton,
    enabled: false,
    id: index + 1,
    position: (index % 8) + 1,
    row: Math.floor(index / 8) + 1,
    text: `键盘 ${index + 1}`,
  }));

  async function mountCloneKeyboard() {
    api.getTelegramBotApi.mockImplementation(async (id: number) => ({
      ...visibilityBot,
      id,
      clone_enabled: true,
    }));
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    const router = await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('添加克隆键盘').disabled).toBe(false));
    return router;
  }

  function keyboardPages(keys: TelegramBotButton[]) {
    api.getTelegramBotButtonsApi
      .mockResolvedValueOnce({
        ...page(keys.slice(0, 100)),
        count: keys.length,
        next: '?page=2',
      })
      .mockResolvedValueOnce({ ...page(keys.slice(100)), count: keys.length });
  }

  it('新增按钮读取上级失败可重试，满位时允许更换显示位置，手填文字不被类型切换覆盖', async () => {
    api.getButtonPresetsApi.mockResolvedValue(page([helpPreset]));
    await mountCloneKeyboard();
    api.getTelegramBotButtonsApi.mockRejectedValueOnce(new Error('请求失败'));
    button('新增按钮').click();
    await vi.waitFor(() => expect(field('按钮类型')).toBeDefined());
    await chooseOption('按钮类型', '预设 · 帮助中心');
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('读取上级按钮失败'),
    );
    expect(button('保存').disabled).toBe(true);
    await enterText('按钮文字', '常用工具');
    await chooseOption('按钮类型', '通知管理');
    expect(field('按钮文字').querySelector('input')?.value).toBe('常用工具');
    keyboardPages(fullKeyboard);
    button('重新加载').click();
    await vi.waitFor(() => expect(button('保存').disabled).toBe(false));
    await chooseOption('显示位置', '底部键盘');
    await vi.waitFor(() =>
      expect(field('上级按钮').textContent).toContain('底部键盘已满'),
    );
    expect(button('保存').disabled).toBe(true);
    await chooseOption('显示位置', '消息按钮');
    await vi.waitFor(() => expect(button('保存').disabled).toBe(false));
    expect(field('行号').querySelector('input')?.value).toBe('1');
    expect(api.createTelegramBotButtonApi).not.toHaveBeenCalled();
  });

  async function openSubmenu(name: string, title = '内置按钮') {
    const summary = await vi.waitFor(() => {
      const result = [
        ...document.querySelectorAll<HTMLElement>('[role="dialog"] summary'),
      ].find((item) => item.textContent?.includes(title));
      if (!result) throw new Error(`找不到${title}设置`);
      return result;
    });
    const details = summary.closest('details');
    if (!details?.open) summary.click();
    const input = details?.querySelector<HTMLInputElement>(
      `input[aria-label="${name}的按钮文字"]`,
    );
    if (!input) throw new Error(`找不到${title} ${name}`);
    return input;
  }

  it('新增按钮按所选模块显示预设，切换模块后只保存当前功能的改动', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    api.getTelegramButtonPresetsApi.mockResolvedValue({
      profile: { home: { ...transfer, text: '我的钱包' } },
      tron_monitor: monitor,
    });
    api.createTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
    button('新增按钮').click();
    await vi.waitFor(() => expect(field('按钮类型')).toBeDefined());
    await chooseOption('按钮类型', '地址监控');
    const transferInput = await openSubmenu('转账监听');
    expect(transferInput.value).toBe('转账监听');
    expect(document.body.textContent).not.toContain('另存为入口');
    visibilitySwitch('启用资源监听').click();
    await nextTick();
    expect(visibilityChecked('启用资源监听')).toBe('false');

    await chooseOption('按钮类型', '个人中心');
    expect(document.querySelector('[aria-label="启用资源监听"]')).toBeNull();
    const wallet = await openSubmenu('我的钱包');
    wallet.value = '打开钱包';
    wallet.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({
          bot: visibilityBot.id,
          module: 'profile',
          submenu: { home: { ...transfer, text: '打开钱包' } },
        }),
      ),
    );
  });

  it('内置动作另存为下级，取消和保存后均保留来源按钮的编辑草稿', async () => {
    const source: TelegramBotButton = {
      ...keyboardButton,
      module: 'tron_monitor',
      placement: 'inline',
      submenu_presets: monitor,
      text: '地址监控',
      url: '',
    };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([source]));
    api.createTelegramBotButtonApi.mockResolvedValue({});
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(source.bot);
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    const input = await openSubmenu(transfer.text);
    await enterText('回调文案', '未保存的来源文案');
    input.value = '监听收款';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();

    for (const action of ['取消', '保存']) {
      const saveAs = document.querySelector<HTMLButtonElement>(
        'button[aria-label="将转账监听另存为入口"]',
      );
      if (!saveAs) throw new Error('找不到转账监听的另存入口');
      saveAs.click();
      await vi.waitFor(() =>
        expect(field('上级按钮').textContent).toContain('#23'),
      );
      expect(field('按钮类型').textContent).toContain('转账监听');
      expect(field('按钮文字').querySelector('input')?.value).toBe('监听收款');
      expect(field('回调文案').querySelector('textarea')?.value).toBe('');
      await enterText('按钮文字', '独立收款提醒');
      if (action === '取消') {
        document.querySelector<HTMLButtonElement>('.ant-modal-close')?.click();
      } else {
        await vi.waitFor(() => expect(button('保存').disabled).toBe(false));
        button('保存').click();
      }
      await vi.waitFor(() =>
        expect(field('回调文案').querySelector('textarea')?.value).toBe(
          '未保存的来源文案',
        ),
      );
      const restored = await openSubmenu(transfer.text);
      expect(restored.value).toBe('监听收款');
      expect(api.updateTelegramBotButtonApi).not.toHaveBeenCalled();
      if (action === '取消') {
        expect(api.createTelegramBotButtonApi).not.toHaveBeenCalled();
      }
    }
    expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        bot: source.bot,
        module: 'tron_transfer',
        parent: source.id,
        submenu: {},
        text: '独立收款提醒',
        url: '',
      }),
    );
    await vi.waitFor(() => expect(button('保存').disabled).toBe(false));
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        source.id,
        expect.objectContaining({
          callback_text: '未保存的来源文案',
          module: source.module,
          submenu: { transfer: { ...transfer, text: '监听收款' } },
        }),
        originalVersion,
      ),
    );
  });

  it('编辑时按按钮本身回填内置文案，恢复预设后提交空覆盖项和原版本', async () => {
    const record: TelegramBotButton = {
      ...keyboardButton,
      module: 'tron_monitor',
      submenu: { resource: { ...resource, text: '资源变动' } },
      submenu_presets: monitor,
      url: '',
    };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([record]));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    const input = await openSubmenu('资源监听');
    expect(input.value).toBe('资源变动');
    button('恢复预设').click();
    await nextTick();
    expect(input.value).toBe('资源监听');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        record.id,
        expect.objectContaining({ module: record.module, submenu: {} }),
        originalVersion,
      ),
    );
  });

  it('编辑地址监控时价格预设可独立恢复，并按完整动作路径保存', async () => {
    const resourceLabel = { ...resource, text: '资源变动' };
    const record: TelegramBotButton = {
      ...keyboardButton,
      module: 'tron_monitor',
      submenu: {
        resource: resourceLabel,
        'price_888.floor': { ...prices.floor, text: '最低售价' },
      },
      submenu_presets: monitorWithPrices,
      url: '',
    };
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([record]));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('编辑').disabled).toBe(false));
    button('编辑').click();
    const resourceInput = await openSubmenu(resource.text);
    const floor = await openSubmenu(
      prices.floor.text,
      '内置按钮 · 888价格监听',
    );
    expect(floor.value).toBe('最低售价');
    const priceGroup = floor.closest('details');
    if (!priceGroup) throw new Error('找不到 888 价格按钮设置');
    button('恢复预设', priceGroup).click();
    await nextTick();
    expect(floor.value).toBe(prices.floor.text);
    expect(resourceInput.value).toBe(resourceLabel.text);
    visibilitySwitch(`启用${prices.rate.text}`).click();
    await nextTick();
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        record.id,
        expect.objectContaining({
          module: 'tron_monitor',
          submenu: {
            resource: resourceLabel,
            'price_888.rate': { ...prices.rate, enabled: false },
          },
        }),
        originalVersion,
      ),
    );
  });

  it('从地址监控切换到 888价格监听时，单独保存内置预设', async () => {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([]));
    api.getTelegramButtonPresetsApi.mockResolvedValue({
      tron_monitor: monitorWithPrices,
      tron_price_888: prices,
    });
    api.createTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
    button('新增按钮').click();
    await vi.waitFor(() => expect(field('按钮类型')).toBeDefined());
    await chooseOption('按钮类型', '地址监控');
    await openSubmenu(prices.rate.text, '内置按钮 · 888价格监听');
    visibilitySwitch(`启用${prices.rate.text}`).click();
    await nextTick();
    expect(visibilityChecked(`启用${prices.rate.text}`)).toBe('false');
    await chooseOption('按钮类型', '888价格监听');
    const mine = await openSubmenu(prices.mine.text);
    expect(visibilityChecked(`启用${prices.rate.text}`)).toBe('true');
    mine.value = '我的提醒';
    mine.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({
          module: 'tron_price_888',
          placement: 'inline',
          submenu: { mine: { ...prices.mine, text: '我的提醒' } },
        }),
      ),
    );
  });

  it('添加克隆键盘会预填机器人、下一行、克隆模块及内置确认键', async () => {
    api.getTelegramBotApi.mockResolvedValue({
      ...visibilityBot,
      clone_enabled: true,
    });
    api.getTelegramBotButtonsApi.mockResolvedValue(
      page([
        keyboardButton,
        { ...keyboardButton, id: 24, parent: 22, row: 20 },
      ]),
    );
    api.getTelegramButtonPresetsApi.mockResolvedValue({
      clone: { confirm: confirmation },
    });
    api.createTelegramBotButtonApi.mockResolvedValue({});
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('添加克隆键盘').disabled).toBe(false));
    button('添加克隆键盘').click();
    const confirmInput = await openSubmenu('确认克隆');
    expect(confirmInput.value).toBe('确认克隆');
    expect(visibilitySwitch('启用确认克隆').disabled).toBe(true);
    expect(field('显示位置').textContent).toContain('底部键盘');
    expect(field('按钮文字').querySelector('input')?.value).toBe('克隆机器人');
    expect(api.createTelegramBotButtonApi).not.toHaveBeenCalled();
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({
          bot: visibilityBot.id,
          module: 'clone',
          parent: null,
          placement: 'keyboard',
          row: keyboardButton.row + 1,
          submenu: {},
          text: '克隆机器人',
          url: '',
        }),
      ),
    );
  });

  it('忽略列表搜索，跨页检查所有键盘位置并跳过已停用按钮占用的空位', async () => {
    await mountCloneKeyboard();
    const input = document.querySelector<HTMLInputElement>(
      'input[aria-label="搜索按钮"]',
    );
    if (!input) throw new Error('找不到搜索框');
    input.value = '帮助';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await nextTick();
    button('搜索').click();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('未找到符合条件的按钮'),
    );
    keyboardPages(
      fullKeyboard.filter((key) => key.row !== 19 || key.position !== 8),
    );
    button('添加克隆键盘').click();
    await vi.waitFor(() =>
      expect(field('行号').querySelector('input')?.value).toBe('19'),
    );
    expect(field('列号').querySelector('input')?.value).toBe('8');
    for (const number of [1, 2]) {
      expect(api.getTelegramBotButtonsApi).toHaveBeenCalledWith({
        bot: visibilityBot.id,
        page: number,
        page_size: 100,
        placement: 'keyboard',
      });
    }
    expect(input.value).toBe('帮助');
  });

  it('键盘已满或已存在同名克隆键时提示处理，避免重复新增', async () => {
    await mountCloneKeyboard();
    keyboardPages(fullKeyboard);
    button('添加克隆键盘').click();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('底部键盘已满'),
    );
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    keyboardPages([
      ...fullKeyboard.slice(0, 100),
      {
        ...keyboardButton,
        id: 101,
        module: 'clone',
        row: 14,
        text: '克隆机器人',
        url: '',
      },
    ]);
    button('添加克隆键盘').click();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('编辑原按钮'),
    );
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(api.createTelegramBotButtonApi).not.toHaveBeenCalled();
  });

  it('续页失败时不使用残缺列表，允许重新获取再打开表单', async () => {
    await mountCloneKeyboard();
    api.getTelegramBotButtonsApi
      .mockResolvedValueOnce({
        ...page([keyboardButton]),
        count: 2,
        next: '?page=2',
      })
      .mockRejectedValueOnce(new Error('请求失败'));
    button('添加克隆键盘').click();
    await vi.waitFor(() =>
      expect(document.body.textContent).toContain('读取底部键盘失败'),
    );
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    button('添加克隆键盘').click();
    await vi.waitFor(() =>
      expect(field('行号').querySelector('input')?.value).toBe('1'),
    );
    expect(document.body.textContent).not.toContain('读取底部键盘失败');
  });

  it('合并重复点击，切换机器人后旧查询不能解锁或覆盖新查询', async () => {
    const router = await mountCloneKeyboard();
    const first = pendingSave<ReturnType<typeof page<TelegramBotButton>>>();
    const second = pendingSave<ReturnType<typeof page<TelegramBotButton>>>();
    api.getTelegramBotButtonsApi.mockReturnValueOnce(first.promise);
    const shortcut = button('添加克隆键盘');
    shortcut.click();
    shortcut.click();
    await nextTick();
    expect(api.getTelegramBotButtonsApi).toHaveBeenCalledTimes(2);
    expect(button('新增按钮').disabled).toBe(true);
    await router.replace({ query: { bot: '20' } });
    await vi.waitFor(() => expect(button('添加克隆键盘').disabled).toBe(false));
    api.getTelegramBotButtonsApi.mockReturnValueOnce(second.promise);
    button('添加克隆键盘').click();
    first.resolve(page([keyboardButton]));
    await first.promise;
    await nextTick();
    expect(button('添加克隆键盘').disabled).toBe(true);
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    second.resolve(page([{ ...keyboardButton, bot: 20, row: 5 }]));
    await vi.waitFor(() =>
      expect(field('行号').querySelector('input')?.value).toBe('6'),
    );
    expect(field('机器人').textContent).toContain('#20');
  });

  it.each([
    { canManage: true, cloneEnabled: false },
    { canManage: false, cloneEnabled: true },
  ])(
    '权限或克隆开关未开放时隐藏克隆快捷入口 $canManage / $cloneEnabled',
    async ({ canManage, cloneEnabled }) => {
      can.mockImplementation(
        (permission) => permission !== 'buttons.manage' || canManage,
      );
      api.getTelegramBotApi.mockResolvedValue({
        ...visibilityBot,
        clone_enabled: cloneEnabled,
      });
      api.getTelegramBotButtonsApi.mockResolvedValue(page([keyboardButton]));
      await mountSettings(visibilityBot.id);
      await vi.waitFor(() =>
        expect(document.querySelector('tbody')?.textContent).toContain(
          keyboardButton.text,
        ),
      );
      expect(document.body.textContent).not.toContain('添加克隆键盘');
    },
  );
});

describe('Telegram 按钮上级', () => {
  const fieldName = '上级按钮';
  const root = '/start（首页）';
  const menu: TelegramBotButton = {
    ...keyboardButton,
    id: 41,
    module: 'menu',
    parent: null,
    parent_text: '/start',
    text: '常用功能',
    url: '',
  };
  const profile: TelegramBotButton = {
    ...menu,
    id: 42,
    module: 'profile',
    parent: menu.id,
    parent_text: menu.text,
    placement: 'inline',
    text: '我的资料',
  };

  async function openEditor(record?: TelegramBotButton) {
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getTelegramBotButtonsApi.mockResolvedValueOnce(
      page(record ? [record] : []),
    );
    await mountSettings(visibilityBot.id);
    const action = record ? '编辑' : '新增按钮';
    await vi.waitFor(() => expect(button(action).disabled).toBe(false));
    button(action).click();
    await vi.waitFor(() => expect(field(fieldName)).toBeDefined());
  }

  it('预设入口可挂在第四层，按上级和显示位置分配空位，保存后还能继续添加下级', async () => {
    const fourth = { ...profile, id: 44, parent: 43, text: '四' };
    const records: TelegramBotButton[] = [
      { ...menu, placement: 'inline', row: 2 },
      profile,
      { ...profile, id: 43, parent: profile.id, text: '三' },
      fourth,
      { ...keyboardButton, id: 45, parent: fourth.id, row: 3 },
      {
        ...keyboardButton,
        enabled: false,
        id: 46,
        parent: fourth.id,
        placement: 'inline',
        row: 6,
      },
    ];
    api.getTelegramBotApi.mockResolvedValue(visibilityBot);
    api.getButtonPresetsApi.mockResolvedValue(page([helpPreset]));
    api.getTelegramBotButtonsApi.mockImplementation(async () =>
      page([...records]),
    );
    api.createTelegramBotButtonApi.mockImplementation(
      async (payload: TelegramBotButtonPayload) => {
        const saved = {
          ...keyboardButton,
          ...payload,
          id: 41 + records.length,
        };
        records.push(saved);
        return saved;
      },
    );
    await mountSettings(visibilityBot.id);
    await vi.waitFor(() => expect(button('新增按钮').disabled).toBe(false));
    button('新增按钮').click();
    await vi.waitFor(() => expect(field('按钮类型')).toBeDefined());
    await chooseOption('按钮类型', '预设 · 帮助中心');
    await vi.waitFor(() =>
      expect(field('行号').querySelector('input')?.value).toBe('3'),
    );
    expect(field(fieldName).textContent).toContain(root);
    expect(field('按钮文字').querySelector('input')?.value).toBe(
      helpPreset.text,
    );
    const path = '常用功能 › 我的资料 › 三 › 四';
    await chooseOption(fieldName, `${path} · 消息按钮 #44`);
    await vi.waitFor(() =>
      expect(field('行号').querySelector('input')?.value).toBe('7'),
    );
    await chooseOption('显示位置', '底部键盘');
    await vi.waitFor(() =>
      expect(field('行号').querySelector('input')?.value).toBe('4'),
    );
    await enterText('按钮文字', '五');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        expect.objectContaining({
          bot: menu.bot,
          callback_text: helpPreset.callback_text,
          module: 'preset',
          parent: fourth.id,
          placement: 'keyboard',
          position: 1,
          preset: helpPreset.id,
          row: 4,
          text: '五',
          url: helpPreset.url,
        }),
      ),
    );

    function tableRow(id: number) {
      const row = document.querySelector(`tbody tr[data-row-key="${id}"]`);
      if (!row) throw new Error(`找不到按钮所在行 #${id}`);
      return row;
    }
    await vi.waitFor(() =>
      expect(button('添加下级', tableRow(47)).disabled).toBe(false),
    );
    expect(tableRow(45).textContent).not.toContain('添加下级');
    button('添加下级', tableRow(47)).click();
    await vi.waitFor(() =>
      expect(field(fieldName).textContent).toContain(`${path} › 五`),
    );
    await enterText('按钮文字', '六');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.createTelegramBotButtonApi).toHaveBeenNthCalledWith(
        2,
        expect.objectContaining({
          module: 'menu',
          parent: 47,
          position: 1,
          row: 1,
          text: '六',
          url: '',
        }),
      ),
    );
  });

  it('将地址监控改为任意上级下的直达消息按钮，不沿用内置覆盖', async () => {
    const transfer = { enabled: true, position: 1, row: 1, text: '转账监听' };
    const monitor: TelegramBotButton = {
      ...keyboardButton,
      module: 'tron_monitor',
      submenu: { transfer: { ...transfer, text: '监听转账' } },
      submenu_presets: { transfer },
      text: '地址监控',
      url: '',
    };
    await openEditor(monitor);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([menu, profile]));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    expect(document.querySelector('[role="dialog"] summary')).not.toBeNull();
    await chooseOption(fieldName, '常用功能 › 我的资料 · 消息按钮 #42');
    await chooseOption('显示位置', '消息按钮');
    await chooseOption('按钮类型', '资源监听');
    expect(document.querySelector('[role="dialog"] summary')).toBeNull();
    expect(field('回调文案').textContent).toContain('文案显示在模块内容前');
    await enterText('按钮文字', '监听资源');
    await enterText('回调文案', '资源变化提醒\n{content}');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        monitor.id,
        expect.objectContaining({
          bot: monitor.bot,
          callback_text: '资源变化提醒\n{content}',
          module: 'tron_resource',
          parent: profile.id,
          placement: 'inline',
          submenu: {},
          text: '监听资源',
          url: '',
        }),
        originalVersion,
      ),
    );
  });

  it(
    '新增默认 /start，跨页选中消息按钮并保存子菜单键盘及文案',
    { timeout: 45_000 },
    async () => {
      await openEditor();
      expect(field(fieldName).textContent).toContain(root);
      const links = Array.from({ length: 99 }, (_, index) => ({
        ...keyboardButton,
        id: index + 100,
      }));
      api.getTelegramBotButtonsApi
        .mockResolvedValueOnce({
          ...page([menu, ...links]),
          count: 101,
          next: '?page=2',
        })
        .mockResolvedValueOnce({ ...page([profile]), count: 101 })
        .mockResolvedValueOnce(
          page([
            { ...menu, id: 43, parent: profile.id, parent_text: profile.text },
          ]),
        );
      api.createTelegramBotButtonApi.mockResolvedValue({});
      await chooseOption(fieldName, '常用功能 › 我的资料 · 消息按钮 #42');
      for (const number of [1, 2]) {
        expect(api.getTelegramBotButtonsApi).toHaveBeenCalledWith({
          bot: menu.bot,
          page: number,
          page_size: 100,
        });
      }
      await chooseOption('显示位置', '底部键盘');
      expect(field('按钮文字').textContent).toContain('↩️ 返回上级');
      await chooseOption('按钮类型', '自定义菜单');
      await enterText('按钮文字', '我的菜单');
      await enterText('回调文案', '请选择一个入口');
      button('保存').click();
      await vi.waitFor(() =>
        expect(api.createTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
          expect.objectContaining({
            bot: menu.bot,
            callback_text: '请选择一个入口',
            module: 'menu',
            parent: profile.id,
            placement: 'keyboard',
            position: 1,
            row: 1,
            text: '我的菜单',
            url: '',
          }),
        ),
      );
      await vi.waitFor(() =>
        expect(document.querySelector('tbody')?.textContent).toContain(
          '我的资料 #42',
        ),
      );
    },
  );

  it('编辑回显原上级，排除链接、自身和全部子孙，可移回一级', async () => {
    await openEditor(profile);
    expect(field(fieldName).textContent).toContain('常用功能 #41');
    const sub = { ...menu, id: 43, parent: profile.id, text: '下一级' };
    const desc = { ...menu, id: 44, parent: sub.id, text: '更深一级' };
    api.getTelegramBotButtonsApi.mockResolvedValue(
      page([keyboardButton, desc, profile, { ...menu, enabled: false }, sub]),
    );
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    openSelect(fieldName);
    await vi.waitFor(() => {
      const labels = [
        ...document.querySelectorAll('.ant-select-item-option'),
      ].map((item) => item.textContent?.trim());
      expect(labels).toEqual([root, '常用功能 · 底部键盘 #41（已停用）']);
    });
    await clickOption(root);
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        profile.id,
        expect.objectContaining({ bot: menu.bot, parent: null }),
        originalVersion,
      ),
    );
  });

  it('原上级已不可用时保留当前选择，主动修改后才能保存', async () => {
    await openEditor(profile);
    api.getTelegramBotButtonsApi.mockResolvedValue(page([profile]));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    openSelect(fieldName);
    await vi.waitFor(() =>
      expect(field(fieldName).textContent).toContain('原上级已不可用'),
    );
    expect(field(fieldName).textContent).toContain('常用功能 #41');
    button('保存').click();
    await vi.waitFor(() =>
      expect(
        field(fieldName).querySelector('.ant-form-item-explain-error')
          ?.textContent,
      ).toContain('原上级已不可用'),
    );
    expect(api.updateTelegramBotButtonApi).not.toHaveBeenCalled();
    await clickOption(root);
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        profile.id,
        expect.objectContaining({ parent: null }),
        originalVersion,
      ),
    );
  });

  it('切换表单机器人清空旧上级，旧请求晚到不能覆盖新候选', async () => {
    const target = { id: 20, name: '另一台机器人' };
    const other = { ...menu, bot: target.id, id: 61, text: '新入口' };
    const late = pendingSave<ReturnType<typeof page<TelegramBotButton>>>();
    api.getTelegramBotsApi.mockResolvedValue(page([target]));
    await openEditor(profile);
    api.getTelegramBotButtonsApi
      .mockReturnValueOnce(late.promise)
      .mockResolvedValueOnce(page([other]))
      .mockResolvedValue(page([]));
    api.updateTelegramBotButtonApi.mockResolvedValue({});
    openSelect(fieldName);
    await vi.waitFor(() =>
      expect(api.getTelegramBotButtonsApi).toHaveBeenCalledTimes(2),
    );
    await chooseOption('机器人', '另一台机器人 #20');
    expect(field(fieldName).textContent).toContain(root);
    await chooseOption(fieldName, '新入口 · 底部键盘 #61');
    expect(api.getTelegramBotButtonsApi).toHaveBeenLastCalledWith({
      bot: target.id,
      page: 1,
      page_size: 100,
    });
    late.resolve(page([menu]));
    await late.promise;
    await nextTick();
    expect(field(fieldName).textContent).toContain('新入口');
    button('保存').click();
    await vi.waitFor(() =>
      expect(api.updateTelegramBotButtonApi).toHaveBeenCalledExactlyOnceWith(
        profile.id,
        expect.objectContaining({ bot: target.id, parent: other.id }),
        originalVersion,
      ),
    );
  });

  it('续页混入其他机器人时丢弃整批候选，重试后可选底部键盘', async () => {
    await openEditor();
    api.getTelegramBotButtonsApi
      .mockResolvedValueOnce({ ...page([menu]), count: 2, next: '?page=2' })
      .mockResolvedValueOnce({ ...page([{ ...profile, bot: 20 }]), count: 2 })
      .mockResolvedValueOnce(page([menu]));
    openSelect(fieldName);
    await vi.waitFor(() =>
      expect(field(fieldName).textContent).toContain('按钮列表已变更'),
    );
    expect(
      document.querySelector('.ant-select-dropdown')?.textContent,
    ).not.toContain(menu.text);
    button('重新加载').click();
    await clickOption('常用功能 · 底部键盘 #41');
    expect(field(fieldName).textContent).not.toContain('按钮列表已变更');
    expect(field(fieldName).textContent).toContain(menu.text);
  });
});
