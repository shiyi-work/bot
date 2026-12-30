<script lang="ts" setup>
import { computed, onBeforeUnmount, onMounted, shallowRef, watch } from 'vue';
import { useRouter } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { useWatermark } from '@vben/hooks';
import { BasicLayout, LockScreen, UserDropdown } from '@vben/layouts';
import { preferences } from '@vben/preferences';
import { useAccessStore, useUserStore } from '@vben/stores';

import { message } from 'ant-design-vue';

import { isEmbeddedReleaseConsole, routeRestriction } from '#/router/access';
import { recheckAccess } from '#/router/guard';
import { useAuthStore } from '#/store';
import { moduleChangeKey } from '#/store/module-change';

const userStore = useUserStore();
const authStore = useAuthStore();
const accessStore = useAccessStore();
const router = useRouter();
const { destroyWatermark, updateWatermark } = useWatermark();
const sessionCheck = shallowRef<HTMLDialogElement>();
const retryCheck = shallowRef(false);
const viewer = computed(() => authStore.session?.user?.id ?? 'local');
const canRender = computed(
  () =>
    isEmbeddedReleaseConsole ||
    (authStore.canEnter &&
      !routeRestriction(
        router.currentRoute.value.matched,
        authStore.capabilities,
        authStore.disabledModules,
      )),
);
let repeatCheck = false;

async function checkRestoredPage() {
  const dialog = sessionCheck.value;
  if (!dialog) return;
  if (document.hidden) {
    repeatCheck = true;
    return;
  }
  if (dialog.open && !retryCheck.value) return;
  retryCheck.value = false;
  // 原生模态框同时阻止主页面和挂到 body 上的编辑弹窗接收输入，无需销毁草稿。
  if (!dialog.open) dialog.showModal();
  try {
    do {
      const afterPending = repeatCheck;
      repeatCheck = false;
      await recheckAccess(router, { afterPending });
    } while (repeatCheck && !document.hidden && dialog.isConnected);
    if (!document.hidden && dialog.isConnected && authStore.canEnter)
      authStore.resumeRevision++;
    dialog.close();
  } catch {
    retryCheck.value = true;
  }
}

function onModuleChange(event: StorageEvent) {
  if (event.key !== moduleChangeKey) return;
  repeatCheck = true;
  void checkRestoredPage();
}

function onPageShow(event: PageTransitionEvent) {
  if (event.persisted) void checkRestoredPage();
}

const menus = computed(() => []);
const AUTO_LOCK_IDLE_MS = 60 * 60 * 1000;

let autoLockTimer: null | number = null;

function clearAutoLockTimer() {
  if (autoLockTimer !== null) {
    window.clearTimeout(autoLockTimer);
    autoLockTimer = null;
  }
}

function triggerAutoLock() {
  if (accessStore.isLockScreen || accessStore.loginExpired) {
    return;
  }
  const password = accessStore.lockScreenPassword;
  if (!password) {
    return;
  }
  accessStore.lockScreen(password);
}

function resetAutoLockTimer() {
  clearAutoLockTimer();
  if (accessStore.isLockScreen || accessStore.loginExpired) {
    return;
  }
  autoLockTimer = window.setTimeout(() => {
    triggerAutoLock();
  }, AUTO_LOCK_IDLE_MS);
}

function handleUserActivity() {
  resetAutoLockTimer();
}

const autoLockEvents: Array<keyof WindowEventMap> = [
  'click',
  'keydown',
  'mousemove',
  'mousedown',
  'scroll',
  'touchstart',
];

const avatar = computed(() => {
  return userStore.userInfo?.avatar ?? preferences.app.defaultAvatar;
});

async function handleLogout() {
  if (authStore.logoutLoading) return;
  try {
    await authStore.logout();
    await router.replace(authStore.canEnter ? '/admin/overview' : LOGIN_PATH);
  } catch {
    message.error('退出登录失败，请重试。');
  }
}

watch(
  () => ({
    enable: preferences.app.watermark,
    content: preferences.app.watermarkContent,
  }),
  async ({ enable, content }) => {
    if (enable) {
      await updateWatermark({
        content:
          content ||
          `${userStore.userInfo?.username} - ${userStore.userInfo?.realName}`,
      });
    } else {
      destroyWatermark();
    }
  },
  {
    immediate: true,
  },
);

watch(
  () => [
    accessStore.isLockScreen,
    accessStore.loginExpired,
    accessStore.lockScreenPassword,
  ],
  () => {
    resetAutoLockTimer();
  },
  { immediate: true },
);

onMounted(() => {
  if (!isEmbeddedReleaseConsole) {
    document.addEventListener('visibilitychange', checkRestoredPage);
    window.addEventListener('pageshow', onPageShow);
    window.addEventListener('storage', onModuleChange);
  }
  for (const eventName of autoLockEvents) {
    window.addEventListener(eventName, handleUserActivity, { passive: true });
  }
  resetAutoLockTimer();
});

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', checkRestoredPage);
  window.removeEventListener('pageshow', onPageShow);
  window.removeEventListener('storage', onModuleChange);
  clearAutoLockTimer();
  for (const eventName of autoLockEvents) {
    window.removeEventListener(eventName, handleUserActivity);
  }
});
</script>

<template>
  <dialog
    v-if="!isEmbeddedReleaseConsole"
    ref="sessionCheck"
    class="m-auto rounded-lg bg-background p-5 text-foreground"
    aria-label="核对访问权限"
    @cancel.prevent
  >
    <p v-if="!retryCheck" role="status">正在核对页面权限和模块状态…</p>
    <template v-else>
      <p role="alert">页面访问状态未能更新，请重试或重新加载页面。</p>
      <button
        type="button"
        class="mt-2 text-primary underline"
        @click="checkRestoredPage"
      >
        重新核对
      </button>
    </template>
  </dialog>
  <BasicLayout
    v-if="canRender"
    :key="viewer"
    class="bot-layout"
    @clear-preferences-and-logout="handleLogout"
    @click-logo="
      router.push({
        name: isEmbeddedReleaseConsole ? 'BotReleases' : 'BotOverview',
      })
    "
  >
    <template #logo-text>
      <span class="bot-brand">Bot 控制台</span>
    </template>
    <template #user-dropdown>
      <button
        v-if="authStore.session?.local_debug_admin"
        type="button"
        class="px-3 text-sm"
        @click="router.push(LOGIN_PATH)"
      >
        本机调试超管 · 切换账号
      </button>
      <UserDropdown
        v-else-if="authStore.session?.authenticated"
        :avatar
        :menus
        :text="userStore.userInfo?.realName"
        @logout="handleLogout"
      />
      <span v-else-if="authStore.session?.local_access" class="px-3 text-sm">
        本地开发
      </span>
    </template>
    <template #lock-screen>
      <LockScreen :avatar @to-login="handleLogout" />
    </template>
  </BasicLayout>
  <div v-else class="p-5" role="status">
    <p>当前页面已暂停访问。若未自动跳转，请重新核对权限。</p>
    <button
      type="button"
      class="text-primary underline"
      @click="checkRestoredPage"
    >
      重新核对权限
    </button>
  </div>
</template>

<style scoped>
.bot-brand {
  overflow: hidden;
  text-overflow: ellipsis;
  font-size: 1.025rem;
  font-weight: 720;
  color: var(--bot-ink);
  letter-spacing: -0.025em;
  white-space: nowrap;
}
</style>
