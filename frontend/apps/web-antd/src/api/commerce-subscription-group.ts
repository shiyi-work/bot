import { requestBotApi } from './bot-api-error';

export interface SubscriptionNotice {
  attempts: number;
  created_at: string;
  detail: string;
  finished_at: null | string;
  kind: 'hour' | 'initial' | 'summary' | 'test';
  request_id: string;
  status: 'cancelled' | 'failed' | 'pending' | 'sending' | 'sent' | 'unknown';
}

export interface SubscriptionGroupBot {
  id: number;
  last_notice: null | SubscriptionNotice;
  last_test: null | SubscriptionNotice;
  name: string;
  ready: boolean;
  reason: string;
  telegram_bot_id: null | string;
}

export interface SubscriptionGroup {
  bots: SubscriptionGroupBot[];
  chat_id: null | string;
  groups: { chat_id: string; title: string }[];
  title: string;
  version: string;
}

export interface GroupTestRequest {
  bot: number;
  request_id: string;
  telegram_bot_id: string;
  version: string;
}

const path = '/commerce/subscription-group/';

export function getSubscriptionGroupApi(signal: AbortSignal) {
  return requestBotApi<SubscriptionGroup>(path, { signal });
}

export function saveSubscriptionGroupApi(
  data: Pick<SubscriptionGroup, 'chat_id' | 'version'>,
) {
  return requestBotApi<SubscriptionGroup>(path, { data, method: 'PATCH' }, [
    'chat_id',
    'version',
  ]);
}

export function testSubscriptionGroupApi(data: GroupTestRequest) {
  return requestBotApi<SubscriptionNotice>(
    `${path}test/`,
    { data, method: 'POST' },
    ['bot', 'telegram_bot_id', 'version', 'request_id'],
  );
}
