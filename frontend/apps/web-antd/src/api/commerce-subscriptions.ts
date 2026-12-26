import type { ServiceKind } from './commerce-services';
import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

export type SubscriptionStatus = 'active' | 'expired';

export interface ShopSubscription {
  bot: number;
  bot_name: string;
  current_expires_at?: null | string;
  current_product_name?: null | string;
  current_reminder_limit?: number;
  current_starts_at?: null | string;
  expires_at: string;
  id: number;
  latest_order: string;
  latest_quantity: number;
  next_expires_at?: null | string;
  next_product_name?: null | string;
  next_reminder_limit?: number;
  next_starts_at?: null | string;
  product: number;
  product_name: string;
  reminder_limit?: number;
  service?: null | number;
  service_kind?: null | ServiceKind;
  service_name?: null | string;
  starts_at: string;
  status: SubscriptionStatus;
  subscription_days: number;
  telegram_bot_id: string;
  telegram_user_id: string;
}

export function getShopSubscriptionsApi(
  params: PaginatedQuery & {
    bot?: number;
    service?: number;
    status?: SubscriptionStatus;
  },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<ShopSubscription>>(
    '/commerce/subscriptions/',
    { params, signal },
    ['bot', 'search', 'service', 'status', 'non_field_errors'],
  );
}
