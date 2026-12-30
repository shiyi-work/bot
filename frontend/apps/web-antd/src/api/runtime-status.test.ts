import { beforeEach, expect, it, vi } from 'vitest';

import { getRuntimeStatusApi, telegramStatusConflict } from './runtime-status';

const request = vi.hoisted(() => vi.fn());
vi.mock('./bot-api-error', () => ({ requestBotApi: request }));

const worker = (key: string) => ({
  key,
  detail: '任务正常',
  heartbeat_at: '2026-12-20T12:00:00Z',
  label: key,
  state: 'running',
});

function byKey<T extends { key: string }>(rows: T[], key: string) {
  const row = rows.find((item) => item.key === key);
  if (!row) throw new Error(`缺少测试数据 ${key}`);
  return row;
}

function snapshot() {
  return {
    active_recharges: 0,
    broadcast_ready: true,
    pending_messages: 2,
    recharge_ready: true,
    services: ['telegram', 'tron'].map((key) => ({
      key,
      detail: '运行中',
      label: key,
      state: 'running',
      workers: [],
    })),
    workers: [
      'run_bot',
      'process_private_messages',
      'scan_tron_blocks',
      'recharge',
    ].map((key) => worker(key)),
  };
}

beforeEach(() => {
  request.mockReset();
});

it('服务为 ready 时分别核对群发和充值的任务心跳', async () => {
  const data = snapshot();
  for (const service of data.services) service.state = 'ready';
  request.mockResolvedValue(data);
  expect(await getRuntimeStatusApi()).toMatchObject({
    broadcast_ready: true,
    recharge_ready: true,
  });

  data.broadcast_ready = false;
  expect(await getRuntimeStatusApi()).toMatchObject({ broadcast_ready: false });
  data.broadcast_ready = true;
  data.workers = data.workers.filter((row) => row.key !== 'scan_tron_blocks');
  expect(await getRuntimeStatusApi()).toMatchObject({
    broadcast_ready: true,
    recharge_ready: null,
  });

  byKey(data.workers, 'process_private_messages').state = 'stale';
  data.recharge_ready = false;
  expect(await getRuntimeStatusApi()).toMatchObject({
    broadcast_ready: null,
    recharge_ready: false,
  });
});

it('缺少服务时保留未知，无法识别的服务状态拒绝整份报告', async () => {
  const data = snapshot();
  data.services.shift();
  request.mockResolvedValue(data);
  expect(await getRuntimeStatusApi()).toMatchObject({
    broadcast_ready: null,
    recharge_ready: true,
  });
  byKey(data.services, 'tron').state = 'invalid';
  await expect(getRuntimeStatusApi()).rejects.toThrow('运行状态响应不完整');
});

it('只读任务接口分别核对投递与充值，缺少核验心跳不会宣称可开单', async () => {
  const data = snapshot();
  data.workers.pop();
  request.mockResolvedValueOnce(data);
  const status = await getRuntimeStatusApi();
  expect(request).toHaveBeenCalledExactlyOnceWith('/runtime-status/', {
    signal: undefined,
    timeout: 10_000,
  });
  expect(status.broadcast_ready).toBe(true);
  expect(status.recharge_ready).toBeNull();
});

it.each(['missing', 'duplicate', 'invalid', 'stopped'])(
  '投递心跳 %s 时重新核对汇总状态',
  async (condition) => {
    const data = snapshot();
    const key = 'process_private_messages';
    if (condition === 'missing')
      data.workers = data.workers.filter((row) => row.key !== key);
    if (condition === 'duplicate') data.workers.push(worker(key));
    if (condition === 'invalid')
      byKey(data.workers, key).heartbeat_at = 'invalid';
    if (condition === 'stopped') byKey(data.workers, key).state = 'stopped';
    request.mockResolvedValueOnce(data);
    const status = await getRuntimeStatusApi();
    expect(status.broadcast_ready).toBeNull();
    expect(
      telegramStatusConflict(status, byKey(status.services, 'telegram')),
    ).toBe(true);
    expect(status.recharge_ready).toBe(true);
  },
);

it('轮询错误不阻断健康投递，投递任务自身异常时不能沿用旧的就绪状态', async () => {
  const data = snapshot();
  byKey(data.services, 'telegram').state = 'error';
  byKey(data.workers, 'run_bot').state = 'error';
  request.mockResolvedValueOnce(data);
  expect(await getRuntimeStatusApi()).toMatchObject({ broadcast_ready: true });
  byKey(data.workers, 'process_private_messages').state = 'error';
  request.mockResolvedValueOnce(data);
  expect(await getRuntimeStatusApi()).toMatchObject({ broadcast_ready: null });
});

it('投递队列按业务条件暂停时，轮询仍可单独运行', async () => {
  const data = snapshot();
  data.broadcast_ready = false;
  Object.assign(byKey(data.workers, 'process_private_messages'), {
    required: false,
    state: 'stopped',
    heartbeat_at: null,
  });
  request.mockResolvedValueOnce(data);
  const status = await getRuntimeStatusApi();
  expect(
    telegramStatusConflict(status, byKey(status.services, 'telegram')),
  ).toBe(false);
});

it('重复服务、不完整报表和错误统计均不得用于操作判断', async () => {
  for (const data of [
    { ...snapshot(), pending_messages: -1 },
    { ...snapshot(), services: [null] },
    {
      ...snapshot(),
      services: [...snapshot().services, ...snapshot().services],
    },
    { ...snapshot(), workers: undefined },
  ]) {
    request.mockResolvedValueOnce(data);
    await expect(getRuntimeStatusApi()).rejects.toThrow('运行状态响应不完整');
  }
});
