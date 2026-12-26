import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  shallowRef,
} from 'vue';

import { useAuthStore } from '#/store';

// 仅具名员工可以处理冻结款。管理群还需超管权限，群成员身份不授予任何能力。
export function useSubscriptionOperator(scope: 'cases' | 'group') {
  const auth = useAuthStore();
  const active = shallowRef(true);
  onActivated(() => {
    active.value = true;
  });
  onDeactivated(() => {
    active.value = false;
  });
  onBeforeUnmount(() => {
    active.value = false;
  });

  return computed(() => {
    if (
      !active.value ||
      !auth.session?.authenticated ||
      auth.session.local_access ||
      !auth.moduleEnabled('commerce') ||
      !auth.moduleEnabled('subscriptions') ||
      !auth.can('commerce.subscriptions.resolve') ||
      (scope === 'group' && !auth.can('commerce.orders'))
    )
      return;
    return auth.session.user?.id;
  });
}
