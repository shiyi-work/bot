import { requestBotApi } from './bot-api-error';

export interface ServiceRow {
  detail: string;
  key: string;
  label: string;
  last_error_at: null | string;
  last_success_at: null | string;
  state: 'error' | 'partial' | 'ready' | 'running' | 'waiting';
  workers: string[];
}

export interface WorkerRow {
  detail: string;
  heartbeat_at: null | string;
  key: string;
  label: string;
  required?: boolean;
  state: 'error' | 'running' | 'stale' | 'stopped' | 'unknown' | 'waiting';
}

export interface RuntimeStatus {
  active_recharges: number;
  // 接口返回布尔值。当就绪结果与同一次读取的服务或心跳矛盾时，客户端标为未知。
  broadcast_ready: boolean | null;
  services: ServiceRow[];
  pending_messages: number;
  recharge_ready: boolean | null;
  workers: WorkerRow[];
}

function isCount(value: number) {
  return Number.isSafeInteger(value) && value >= 0;
}

function hasIdentity(row: ServiceRow | WorkerRow) {
  return (
    typeof row?.key === 'string' &&
    /^[a-z][a-z0-9_]*$/u.test(row.key) &&
    typeof row.label === 'string' &&
    typeof row.detail === 'string' &&
    typeof row.state === 'string'
  );
}

export function observedWorker(data: RuntimeStatus, key: string) {
  const matches = data.workers.filter((worker) => worker.key === key);
  const worker = matches[0];
  if (
    !worker ||
    matches.length !== 1 ||
    (worker.required !== undefined && typeof worker.required !== 'boolean') ||
    (worker.required === false &&
      (worker.state !== 'stopped' || worker.heartbeat_at !== null)) ||
    !['error', 'running', 'stale', 'stopped', 'unknown', 'waiting'].includes(
      worker.state,
    ) ||
    (worker.state === 'running' &&
      (typeof worker.heartbeat_at !== 'string' ||
        !Number.isFinite(Date.parse(worker.heartbeat_at))))
  )
    return undefined;
  return worker;
}

// 轮询可独立运行。旧服务端未标明停用时，缺少投递心跳仍需复核。
export function telegramStatusConflict(data: RuntimeStatus, row: ServiceRow) {
  if (row.key !== 'telegram' || row.state !== 'running') return false;
  const delivery = observedWorker(data, 'process_private_messages');
  return (
    data.broadcast_ready === null ||
    observedWorker(data, 'run_bot')?.state !== 'running' ||
    (delivery?.state !== 'running' && delivery?.required !== false)
  );
}

function verifyReadiness(
  data: RuntimeStatus,
  ready: boolean,
  network: string,
  tasks: string[],
) {
  if (!ready) return false;
  // checked 已验证服务状态。聚合状态包含多个独立任务，就绪仍须核对本操作的心跳。
  if (!data.services.some((item) => item.key === network)) return null;
  return tasks.every((key) => observedWorker(data, key)?.state === 'running')
    ? true
    : null;
}

function checked(data: RuntimeStatus) {
  // 缺少任务或统计值时，不能把它当成已就绪或零积压。
  if (
    typeof data?.broadcast_ready !== 'boolean' ||
    typeof data.recharge_ready !== 'boolean' ||
    !isCount(data.pending_messages) ||
    !isCount(data.active_recharges) ||
    !Array.isArray(data.workers) ||
    !data.workers.every((worker) => hasIdentity(worker)) ||
    !Array.isArray(data.services) ||
    !data.services.every(
      (row: ServiceRow) =>
        hasIdentity(row) &&
        ['error', 'partial', 'ready', 'running', 'waiting'].includes(
          row.state,
        ) &&
        Array.isArray(row.workers) &&
        row.workers.every((key) => typeof key === 'string'),
    ) ||
    new Set(data.services.map((row: ServiceRow) => row.key)).size !==
      data.services.length
  ) {
    throw new Error('运行状态响应不完整');
  }
  return {
    ...data,
    broadcast_ready: verifyReadiness(data, data.broadcast_ready, 'telegram', [
      'process_private_messages',
    ]),
    recharge_ready: verifyReadiness(data, data.recharge_ready, 'tron', [
      'scan_tron_blocks',
      'recharge',
    ]),
  };
}

export function getRuntimeStatusApi(signal?: AbortSignal) {
  return requestBotApi<RuntimeStatus>('/runtime-status/', {
    signal,
    timeout: 10_000,
  }).then(checked);
}
