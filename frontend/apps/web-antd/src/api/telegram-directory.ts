import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

interface DirectoryBot {
  id: number;
  name: string;
}

export function getDirectoryBotsApi(params: PaginatedQuery) {
  return requestBotApi<DrfPaginatedResponse<DirectoryBot>>('/bots/', {
    params: { ...params, directory: 1 },
  });
}

export function getDirectoryBotApi(id: number) {
  return requestBotApi<DirectoryBot>(`/bots/${id}/`, {
    params: { directory: 1 },
  });
}

export interface TelegramDirectoryEntry {
  bot: number;
  bot_name: string;
}

export interface TelegramUser extends TelegramDirectoryEntry {
  balance_version?: null | string;
  first_name: string;
  first_seen_at: null | string;
  id: number;
  is_active: boolean;
  is_bot: boolean;
  language_code: string;
  last_name: string;
  last_seen_at: null | string;
  message_count: number;
  telegram_bot_id?: null | string;
  telegram_id: number | string;
  trx_available?: null | string;
  trx_balance?: null | string;
  trx_frozen?: null | string;
  username: string;
  usdt_available?: null | string;
  usdt_balance?: null | string;
  usdt_frozen?: null | string;
}

type NotificationSwitches = Record<
  | 'authorization'
  | 'permission'
  | 'private'
  | 'resource'
  | 'transfer'
  | 'trc10'
  | 'usdt_freeze',
  boolean
>;

type SubscriptionFields = {
  bandwidth_threshold: string;
  energy_threshold: string;
  incoming_only: boolean;
  resource_enabled: boolean;
  transfer_enabled: boolean;
  trx_threshold: string;
  usdt_threshold: string;
};

export type BarkContentMode = 'full' | 'private' | 'summary';

export interface BarkContentSettings {
  mode: BarkContentMode;
  pending: Exclude<BarkContentMode, 'private'> | null;
}

export interface UserNotificationSettings {
  bark_content?: BarkContentSettings | null;
  revision: string;
  subscriptions: Array<
    SubscriptionFields & {
      address: string;
      address_enabled: boolean;
      id: number;
    }
  >;
  switches: NotificationSwitches;
}

export interface NotificationSettingsUpdate {
  bark_content?: BarkContentMode;
  revision: string;
  subscriptions?: Array<Partial<SubscriptionFields> & { id: number }>;
  switches?: Partial<NotificationSwitches>;
}

export interface TelegramGroup extends TelegramDirectoryEntry {
  first_seen_at: null | string;
  group_type: 'channel' | 'group' | 'supergroup' | string;
  id: number;
  is_active: boolean;
  last_seen_at: null | string;
  message_count: number;
  member_count: number;
  telegram_id: number | string;
  title: string;
  username: string;
}

export interface TelegramGroupMember extends TelegramDirectoryEntry {
  first_name: string;
  first_spoke_at: string;
  group: number;
  group_telegram_id: number | string;
  group_title: string;
  id: number;
  last_name: string;
  last_spoke_at: string;
  message_count: number;
  telegram_user_id: number | string;
  user: number;
  username: string;
}

type TelegramDirectoryQuery = PaginatedQuery & { bot: number };

export type TelegramMemberListQuery = TelegramDirectoryQuery & {
  group?: number;
};

export function getTelegramUsersApi(params: TelegramDirectoryQuery) {
  return requestBotApi<DrfPaginatedResponse<TelegramUser>>('/users/', {
    params,
  });
}

export function getUserNotificationSettingsApi(
  id: number,
  bot: number,
  signal: AbortSignal,
) {
  return requestBotApi<UserNotificationSettings>(
    `/users/${id}/notification-settings/`,
    { params: { bot }, signal },
  );
}

export function updateUserNotificationSettingsApi(
  id: number,
  bot: number,
  data: NotificationSettingsUpdate,
) {
  return requestBotApi<UserNotificationSettings>(
    `/users/${id}/notification-settings/`,
    { data, method: 'PATCH', params: { bot } },
    ['bark_content'],
  );
}

export function getTelegramGroupsApi(params: TelegramDirectoryQuery) {
  return requestBotApi<DrfPaginatedResponse<TelegramGroup>>('/groups/', {
    params,
  });
}

export function getTelegramGroupApi(id: number, bot: number) {
  return requestBotApi<TelegramGroup>(`/groups/${id}/`, {
    params: { bot },
  });
}

export function getTelegramGroupMembersApi(params: TelegramMemberListQuery) {
  return requestBotApi<DrfPaginatedResponse<TelegramGroupMember>>('/members/', {
    params,
  });
}
