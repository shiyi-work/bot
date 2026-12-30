import type { RouteLocationNormalized, Router } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';
import { preferences } from '@vben/preferences';
import { isAxiosError } from '@vben/request';
import { useAccessStore } from '@vben/stores';
import { startProgress, stopProgress } from '@vben/utils';

import { requestClient } from '#/api/request';
import { accessRoutes } from '#/router/routes';
import { useAuthStore } from '#/store';

import {
  createAccessMenus,
  isEmbeddedReleaseConsole,
  loginDestination,
  routeRestriction,
} from './access';

function setupCommonGuard(router: Router) {
  const loadedPaths = new Set<string>();
  router.beforeEach((to) => {
    to.meta.loaded = loadedPaths.has(to.path);
    if (!to.meta.loaded && preferences.transition.progress) startProgress();
  });
  router.afterEach((to) => {
    loadedPaths.add(to.path);
    if (preferences.transition.progress) stopProgress();
  });
}

function loginRoute(to: RouteLocationNormalized) {
  return { path: LOGIN_PATH, query: { redirect: to.fullPath }, replace: true };
}

function restrictedDestination(
  route: RouteLocationNormalized,
  auth: ReturnType<typeof useAuthStore>,
) {
  const restriction = routeRestriction(
    route.matched,
    auth.capabilities,
    auth.disabledModules,
  );
  if (!restriction) return;
  // 仅有资金处理权限的员工也要能从默认首页进入自己的待办。
  if (
    route.name === 'BotOverview' &&
    (!auth.moduleEnabled('dashboard') || !auth.can('dashboard.read'))
  ) {
    const [first] = useAccessStore().accessMenus;
    if (first)
      return {
        path: first.children?.[0]?.path ?? first.path,
        replace: true,
      };
  }
  // 只携带已匹配的路由名，避免将原页面的查询条件或记录标识带入提示页。
  const blocked =
    restriction.type === 'module' && typeof route.name === 'string'
      ? route.name
      : undefined;
  return {
    name: 'BackofficeForbidden',
    query: blocked ? { blocked } : {},
    replace: true,
  };
}

export function updateMenus(router: Router) {
  const auth = useAuthStore();
  const access = useAccessStore();
  access.setAccessMenus(
    auth.canEnter
      ? createAccessMenus(
          accessRoutes,
          router,
          auth.capabilities,
          auth.disabledModules,
        )
      : [],
  );
}

const pendingChecks = new WeakMap<Router, Promise<void>>();

async function checkCurrentRoute(router: Router) {
  const auth = useAuthStore();
  await auth.refreshSession().catch(() => null);
  updateMenus(router);
  const current = router.currentRoute.value;
  if (current.path === LOGIN_PATH) return;
  const destination = auth.canEnter
    ? restrictedDestination(current, auth)
    : loginRoute(current);
  if (destination) {
    await router.replace(destination);
    const latest = router.currentRoute.value;
    if (
      latest.path !== LOGIN_PATH &&
      (!auth.canEnter || restrictedDestination(latest, auth))
    )
      throw new Error('未能切换至可访问的页面');
  }
}

export function recheckAccess(
  router: Router,
  { afterPending = false } = {},
): Promise<void> {
  const pending = pendingChecks.get(router);
  // 已在途的会话读取可能早于另一个窗口的模块变更或页面重新可见。
  if (pending)
    return afterPending ? pending.then(() => recheckAccess(router)) : pending;
  const check = checkCurrentRoute(router).finally(() =>
    pendingChecks.delete(router),
  );
  pendingChecks.set(router, check);
  return check;
}

function setupAccessGuard(router: Router) {
  if (isEmbeddedReleaseConsole) {
    router.beforeEach((to) => {
      if (to.name !== 'BotReleases')
        return { name: 'BotReleases', replace: true };
    });
    return;
  }

  router.beforeEach(async (to) => {
    const auth = useAuthStore();
    if (!auth.session && !auth.sessionError) {
      await auth.refreshSession().catch(() => null);
    }
    updateMenus(router);

    if (to.path === LOGIN_PATH) {
      // 本机调试不建立登录会话，允许随时切换为普通员工。
      if (auth.session?.authenticated && !auth.session.local_debug_admin)
        return loginDestination(to.query.redirect);
      return;
    }
    if (!auth.canEnter) return loginRoute(to);
    return restrictedDestination(to, auth);
  });

  // 异步组件加载期间可能已在另一窗口关闭模块或退出登录。
  router.beforeResolve((to) => {
    if (to.path === LOGIN_PATH) return;
    const auth = useAuthStore();
    if (!auth.canEnter) return loginRoute(to);
    return restrictedDestination(to, auth);
  });

  requestClient.addResponseInterceptor({
    rejected: (error: unknown) => {
      if (
        isAxiosError(error) &&
        [401, 403].includes(error.response?.status ?? 0)
      ) {
        void recheckAccess(router).catch(() => undefined);
      }
      return Promise.reject(error);
    },
  });
}

export function createRouterGuard(router: Router) {
  setupCommonGuard(router);
  setupAccessGuard(router);
}
