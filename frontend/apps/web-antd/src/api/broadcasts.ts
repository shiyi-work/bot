import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

interface BroadcastDraft {
  bot: number;
  text: string;
}

interface BroadcastAudience extends BroadcastDraft {
  bot_name: string;
  telegram_bot_id: string;
  total: number;
}

export interface BroadcastPreview extends BroadcastAudience {
  confirmation: null | string;
}

export interface Broadcast extends BroadcastAudience {
  cancelled: number;
  cancelled_at: null | string;
  created_at: string;
  failed: number;
  pending: number;
  request_id: string;
  retry_at: null | string;
  sending: number;
  sent: number;
  unknown: number;
}

const path = '/broadcasts/';

export function previewBroadcastApi(data: BroadcastDraft) {
  return requestBotApi<BroadcastPreview>(
    `${path}preview/`,
    { data, method: 'POST' },
    ['bot', 'text'],
  );
}

export function createBroadcastApi(
  data: BroadcastDraft & { confirmation: string },
) {
  return requestBotApi<Broadcast>(path, { data, method: 'POST' }, [
    'bot',
    'text',
    'confirmation',
  ]);
}

export function getBroadcastsApi(
  params: Pick<PaginatedQuery, 'page' | 'page_size'> & { bot: number },
  signal?: AbortSignal,
  pendingOnly = false,
) {
  const url = pendingOnly ? `${path}pending/` : path;
  return requestBotApi<DrfPaginatedResponse<Broadcast>>(url, {
    params,
    signal,
  });
}

export function cancelBroadcastApi({ bot, request_id }: Broadcast) {
  return requestBotApi<Broadcast>(`${path}${request_id}/cancel/`, {
    data: { bot },
    method: 'POST',
  });
}
