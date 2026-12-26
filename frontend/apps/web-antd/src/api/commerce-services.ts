import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

export type ServiceKind = 'external' | 'reminder';

export interface ServiceFields {
  description: string;
  enabled: boolean;
  name: string;
}

export interface NewService extends ServiceFields {
  bot: number;
  key: string;
  kind: ServiceKind;
  telegram_bot_id: string;
}

export interface CommerceService extends NewService {
  bot_name: string;
  created_at: string;
  external_ready: boolean;
  id: number;
  revision: string;
}

const path = '/commerce/services/';
const fields = [
  'bot',
  'telegram_bot_id',
  'key',
  'kind',
  'name',
  'description',
  'enabled',
  'revision',
  'non_field_errors',
];

export function getCommerceServicesApi(
  params: PaginatedQuery & {
    bot?: number;
    enabled?: boolean;
    kind?: ServiceKind;
  },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<CommerceService>>(
    path,
    { params, signal },
    [...fields, 'search'],
  );
}

export function createCommerceServiceApi(data: NewService) {
  return requestBotApi<CommerceService>(path, { data, method: 'POST' }, fields);
}

export function updateCommerceServiceApi(
  { bot, id, revision }: CommerceService,
  changes: ServiceFields,
) {
  return requestBotApi<CommerceService>(
    `${path}${id}/`,
    { data: { ...changes, bot, revision }, method: 'PATCH' },
    fields,
  );
}
