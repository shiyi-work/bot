import type { CommerceCurrency } from './commerce';
import type { ServiceKind } from './commerce-services';
import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

export type ProductKind = 'ordinary' | 'subscription';

export interface ProductFields {
  cdk_enabled?: boolean;
  currency: CommerceCurrency;
  description: string;
  enabled: boolean;
  name: string;
  position: number;
  price: string;
  reminder_limit?: number;
  row: number;
  stock: null | number;
  subscription_days: number;
}

export interface CommerceProduct extends ProductFields {
  bot: number;
  bot_name: string;
  cdk_enabled: boolean;
  id: number;
  reserved_stock?: number;
  service?: null | number;
  service_enabled?: boolean;
  service_kind?: null | ServiceKind;
  service_name?: null | string;
  service_telegram_bot_id?: string;
  readonly sort_order: number;
  telegram_bot_id: null | string;
  version: string;
}

export type ProductSlot = Pick<CommerceProduct, 'bot' | 'position' | 'row'>;

export type NewProduct = ProductFields & {
  bot: number;
  request_id: string;
  service?: number;
};

export interface ProductPublication {
  items: Pick<CommerceProduct, 'bot' | 'id' | 'version'>[];
  request_id: string;
}

const productsPath = '/commerce/products/';
const validationFields = [
  'bot',
  'name',
  'description',
  'currency',
  'price',
  'row',
  'position',
  'stock',
  'service',
  'reminder_limit',
  'subscription_days',
  'enabled',
  'cdk_enabled',
  'version',
  'request_id',
  'non_field_errors',
];

export function getCommerceProductsApi(
  params: PaginatedQuery & {
    bot?: number;
    enabled?: boolean;
    kind?: ProductKind;
    service?: number;
  },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<CommerceProduct>>(
    productsPath,
    { params, signal },
    ['bot', 'search', 'enabled', 'kind', 'service', 'non_field_errors'],
  );
}

export function getCommerceProductApi(id: number, signal?: AbortSignal) {
  return requestBotApi<CommerceProduct>(`${productsPath}${id}/`, { signal });
}

export function getNextProductSlotApi(bot: number, signal?: AbortSignal) {
  return requestBotApi<ProductSlot>(
    `${productsPath}next-slot/`,
    { params: { bot }, signal },
    ['bot', 'row', 'position'],
  );
}

export function createCommerceProductApi(data: NewProduct) {
  return requestBotApi<CommerceProduct>(
    productsPath,
    { data, method: 'POST' },
    validationFields,
  );
}

export function updateCommerceProductApi(
  { bot, id, version }: CommerceProduct,
  changes: Partial<ProductFields>,
) {
  return requestBotApi<CommerceProduct>(
    `${productsPath}${id}/`,
    { data: { ...changes, bot, version }, method: 'PATCH' },
    validationFields,
  );
}

export function publishCommerceProductsApi(data: ProductPublication) {
  return requestBotApi<{ published: number[]; replayed: boolean }>(
    `${productsPath}batch-publish/`,
    { data, method: 'POST' },
    ['items', 'request_id', 'non_field_errors'],
  );
}
