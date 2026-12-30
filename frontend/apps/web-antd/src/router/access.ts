import type { RouteMeta, Router, RouteRecordRaw } from 'vue-router';

import { generateMenus } from '@vben/utils';

export const isEmbeddedReleaseConsole =
  import.meta.env.BASE_URL === '/version-management/';

export function hasRouteAccess(
  meta: RouteMeta | undefined,
  capabilities: readonly string[],
  disabled: readonly string[],
) {
  const key = meta?.moduleKey;
  if (typeof key === 'string' && disabled.includes(key)) return false;
  if (!meta?.authority) return true;
  if (meta.requireAllAuthorities === true)
    return meta.authority.every((code) => capabilities.includes(code));
  return meta.authority.some((code) => {
    if (!capabilities.includes(code)) return false;
    // 订单中心至少要有一种已开启且当前用户可读的订单来源。
    if (key !== 'order_center') return true;
    return !disabled.includes(
      code === 'commerce.recharges' ? 'recharge' : 'orders',
    );
  });
}

// 角色对父子路由均有权时，才允许解释模块状态。订单中心还需校验可读来源。
export function routeRestriction(
  matched: readonly { meta: RouteMeta }[],
  capabilities: readonly string[],
  disabled: readonly string[],
) {
  if (!matched.every(({ meta }) => hasRouteAccess(meta, capabilities, [])))
    return { type: 'permission' } as const;
  const blocked = matched.find(
    ({ meta }) => !hasRouteAccess(meta, capabilities, disabled),
  );
  if (!blocked) return;
  const { moduleKey, title } = blocked.meta;
  if (moduleKey === 'order_center' && !disabled.includes(moduleKey))
    return {
      type: 'module',
      reason: '订单中心可读取的订单来源均已关闭',
    } as const;
  return { type: 'module', reason: `“${title}”模块已关闭` } as const;
}

function accessibleRoutes(
  routes: RouteRecordRaw[],
  capabilities: readonly string[],
  disabled: readonly string[],
): RouteRecordRaw[] {
  return routes.flatMap<RouteRecordRaw>((route) => {
    if (!hasRouteAccess(route.meta, capabilities, disabled)) return [];
    if (!route.children) return [route];
    const children = accessibleRoutes(route.children, capabilities, disabled);
    return children.length === 0 ? [] : [{ ...route, children }];
  });
}

export function createAccessMenus(
  routes: RouteRecordRaw[],
  router: Router,
  capabilities: readonly string[],
  disabled: readonly string[] = [],
) {
  return generateMenus(
    accessibleRoutes(routes, capabilities, disabled),
    router,
  );
}

export function loginDestination(redirect: unknown) {
  return typeof redirect === 'string' &&
    redirect.startsWith('/admin/') &&
    !redirect.includes('\\')
    ? redirect
    : '/admin/overview';
}
