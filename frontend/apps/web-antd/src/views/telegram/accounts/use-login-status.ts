import type { TelegramAccountLoginRuntimeStatus } from '#/api/telegram-accounts';

import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  shallowRef,
  watch,
} from 'vue';

import { getTelegramAccountLoginRuntimeStatusApi } from '#/api/telegram-accounts';
import { useAuthStore } from '#/store';

export function useLoginStatus() {
  const auth = useAuthStore();
  const active = shallowRef(true);
  const status = shallowRef<TelegramAccountLoginRuntimeStatus>();
  const busy = shallowRef(false);
  const allowed = computed(
    () =>
      active.value &&
      auth.can('accounts.manage') &&
      auth.moduleEnabled('accounts'),
  );
  const ready = computed(
    () => allowed.value && !busy.value && status.value?.ready === true,
  );
  let revision = 0;

  async function refresh() {
    const current = ++revision;
    status.value = undefined;
    busy.value = allowed.value;
    if (!allowed.value) return;
    try {
      const next = await getTelegramAccountLoginRuntimeStatusApi();
      if (current === revision) status.value = next;
    } catch {
      if (current === revision) status.value = undefined;
    } finally {
      if (current === revision) busy.value = false;
    }
  }

  watch(
    [allowed, () => auth.session?.user?.id, () => auth.resumeRevision],
    refresh,
    {
      immediate: true,
      flush: 'sync',
    },
  );
  onActivated(() => {
    active.value = true;
  });
  onDeactivated(() => {
    active.value = false;
  });
  onBeforeUnmount(() => {
    revision++;
  });
  return { busy, ready, refresh, status };
}
