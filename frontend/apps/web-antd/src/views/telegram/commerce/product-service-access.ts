import type { CommerceProduct } from '#/api/commerce-products';

import { computed } from 'vue';

import { useAuthStore } from '#/store';

export function useServiceAccess() {
  const auth = useAuthStore();
  return computed(
    () =>
      !!auth.session?.authenticated &&
      !!auth.session.user?.id &&
      auth.can('commerce.products.manage') &&
      auth.moduleEnabled('subscriptions') &&
      auth.moduleEnabled('products') &&
      auth.moduleEnabled('commerce'),
  );
}

export function serviceBlocker(item: CommerceProduct) {
  if (!item.service) return '';
  if (
    !item.telegram_bot_id ||
    item.telegram_bot_id !== item.service_telegram_bot_id
  )
    return '机器人身份已变更';
  if (item.service_kind === 'external') return '外部服务待接入';
  if (!item.service_enabled) return '服务已停用';
  return '';
}

export function canPublishInBatch(item: CommerceProduct) {
  return (
    !!item.service &&
    !item.enabled &&
    !serviceBlocker(item) &&
    (item.stock === null || item.stock > (item.reserved_stock ?? 0))
  );
}
