import type { RouteRecordRaw } from 'vue-router';

import {
  Bell,
  Boxes,
  CalendarClock,
  LayoutDashboard,
  LayoutGrid,
  Link2,
  Logs,
  MailCheck,
  MessageCircle,
  MessageSquareCode,
  MonitorSmartphone,
  PackageSearch,
  Server,
  Settings2,
  ShoppingCart,
  Users,
} from '@vben/icons';

const routes: RouteRecordRaw[] = [
  {
    name: 'BotOverview',
    path: '/admin/overview',
    component: () => import('#/views/telegram/overview/index.vue'),
    meta: {
      affixTab: true,
      moduleKey: 'dashboard',
      authority: ['dashboard.read'],
      icon: LayoutDashboard,
      order: 0,
      title: '运行总览',
    },
  },
  {
    meta: { icon: MessageSquareCode, order: 10, title: 'Telegram 管理' },
    name: 'TelegramBotConsole',
    path: '/admin',
    redirect: '/admin/overview',
    children: [
      {
        name: 'TelegramBots',
        path: 'telegram-bots',
        component: () => import('#/views/telegram/bots/index.vue'),
        meta: {
          authority: ['bots.read'],
          icon: MessageSquareCode,
          title: '机器人管理',
        },
      },
      {
        name: 'TelegramAccounts',
        path: 'telegram-accounts',
        component: () => import('#/views/telegram/accounts/index.vue'),
        meta: {
          moduleKey: 'accounts',
          authority: ['accounts.manage'],
          icon: MonitorSmartphone,
          title: 'Telegram 账号',
        },
      },
      {
        name: 'TelegramBotButtons',
        path: 'telegram-buttons',
        component: () => import('#/views/telegram/buttons/index.vue'),
        meta: {
          authority: ['buttons.read'],
          fullPathKey: false,
          icon: Link2,
          title: '按钮设置',
        },
      },
      {
        name: 'TelegramBroadcasts',
        path: 'broadcasts',
        component: () => import('#/views/telegram/broadcasts/index.vue'),
        meta: {
          // 暂停后仍需先取消积压群发。页面单独控制编辑器和历史范围。
          authority: ['broadcasts.manage'],
          fullPathKey: false,
          icon: MailCheck,
          title: '消息群发',
        },
      },
      {
        name: 'TelegramPrivateNotices',
        path: 'private-notices',
        component: () => import('#/views/telegram/private-notices/index.vue'),
        meta: {
          moduleKey: 'private_notices',
          authority: ['settings.manage'],
          icon: Bell,
          title: '私聊通知',
        },
      },
      {
        name: 'TelegramBark',
        path: 'bark',
        component: () => import('#/views/telegram/bark/index.vue'),
        meta: {
          moduleKey: 'bark',
          authority: ['settings.manage'],
          icon: Bell,
          title: 'Bark 通知',
        },
      },
    ],
  },
  {
    name: 'TelegramDirectory',
    path: '/admin/telegram-directory',
    redirect: '/admin/telegram-users',
    meta: {
      icon: Users,
      order: 20,
      title: '用户与群组',
    },
    children: [
      {
        name: 'TelegramUsers',
        path: '/admin/telegram-users',
        component: () => import('#/views/telegram/users/index.vue'),
        meta: {
          authority: ['directory.read'],
          fullPathKey: false,
          icon: Users,
          title: '用户列表',
        },
      },
      {
        name: 'TelegramGroups',
        path: '/admin/telegram-groups',
        component: () => import('#/views/telegram/groups/index.vue'),
        meta: {
          authority: ['directory.read'],
          fullPathKey: false,
          icon: MessageCircle,
          title: '群组列表',
        },
      },
      {
        name: 'TelegramGroupMembers',
        path: '/admin/telegram-group-members',
        component: () => import('#/views/telegram/group-members/index.vue'),
        meta: {
          authority: ['directory.read'],
          fullPathKey: false,
          icon: Users,
          title: '群组成员',
        },
      },
    ],
  },
  {
    name: 'TronAddresses',
    path: '/admin/tron-addresses',
    component: () => import('#/views/telegram/tron-addresses/index.vue'),
    meta: {
      moduleKey: 'tron',
      authority: ['tron.read'],
      fullPathKey: false,
      icon: LayoutDashboard,
      order: 30,
      title: 'TRON 地址监控',
    },
  },
  {
    name: 'Lightsail',
    path: '/admin/lightsail',
    component: () => import('#/views/telegram/lightsail/index.vue'),
    meta: {
      authority: ['lightsail.manage'],
      icon: Server,
      moduleKey: 'lightsail',
      order: 36,
      title: 'AWS 光帆',
    },
  },
  {
    name: 'ModuleManagement',
    path: '/admin/modules',
    component: () => import('#/views/telegram/modules/index.vue'),
    meta: {
      authority: ['modules.manage'],
      icon: LayoutGrid,
      order: 38,
      title: '模块管理',
    },
  },
  {
    name: 'TelegramBotSettings',
    path: '/admin/settings',
    component: () => import('#/views/telegram/settings/index.vue'),
    meta: {
      fullPathKey: false,
      authority: ['settings.manage'],
      icon: Settings2,
      order: 40,
      title: '运行设置',
    },
  },
  {
    name: 'StaffManagement',
    path: '/admin/staff',
    component: () => import('#/views/telegram/staff/index.vue'),
    meta: {
      authority: ['staff.manage'],
      moduleKey: 'staff',
      icon: Users,
      order: 39,
      title: '员工与权限',
    },
  },
  {
    name: 'OperationLogs',
    path: '/admin/logs',
    component: () => import('#/views/telegram/operation-logs/index.vue'),
    meta: {
      authority: ['logs.read'],
      icon: Logs,
      order: 45,
      title: '日志管理',
    },
  },
  {
    name: 'Commerce',
    path: '/admin/commerce',
    redirect: '/admin/commerce/center',
    meta: {
      moduleKey: 'commerce',
      icon: ShoppingCart,
      order: 35,
      title: '订单系统',
    },
    children: [
      {
        name: 'CommerceCenter',
        path: 'center',
        component: () => import('#/views/telegram/commerce/order-center.vue'),
        meta: {
          moduleKey: 'order_center',
          authority: [
            'commerce.orders.read',
            'commerce.orders',
            'commerce.recharges',
          ],
          icon: LayoutDashboard,
          title: '订单中心',
        },
      },
      {
        name: 'CommerceUsers',
        path: 'users',
        component: () => import('#/views/telegram/commerce/users.vue'),
        meta: {
          authority: ['commerce.orders', 'directory.read', 'bots.read'],
          requireAllAuthorities: true,
          fullPathKey: false,
          icon: Users,
          title: '订单用户',
        },
      },
      {
        name: 'CommerceProducts',
        path: 'products',
        component: () => import('#/views/telegram/commerce/products.vue'),
        meta: {
          moduleKey: 'products',
          authority: ['commerce.products.manage'],
          icon: Boxes,
          title: '商品管理',
        },
      },
      {
        name: 'CommerceSubscriptions',
        path: 'subscriptions',
        component: () => import('#/views/telegram/commerce/subscriptions.vue'),
        meta: {
          moduleKey: 'subscriptions',
          authority: ['commerce.subscriptions.read'],
          icon: CalendarClock,
          title: '商品订阅',
        },
      },
      {
        name: 'SubscriptionCases',
        path: 'subscription-cases',
        component: () =>
          import('#/views/telegram/commerce/subscription-cases.vue'),
        meta: {
          moduleKey: 'subscriptions',
          authority: ['commerce.subscriptions.resolve'],
          icon: MailCheck,
          title: '订阅异常待办',
        },
      },
      {
        name: 'SubscriptionNotifications',
        path: 'subscription-notifications',
        component: () =>
          import('#/views/telegram/commerce/subscription-notifications.vue'),
        meta: {
          moduleKey: 'subscriptions',
          authority: ['commerce.orders', 'commerce.subscriptions.resolve'],
          requireAllAuthorities: true,
          icon: Bell,
          title: '订阅管理群',
        },
      },
      {
        name: 'CommerceOrders',
        path: 'orders',
        component: () => import('#/views/telegram/commerce/orders.vue'),
        meta: {
          moduleKey: 'orders',
          authority: ['commerce.orders.read', 'commerce.orders'],
          icon: PackageSearch,
          title: '商城订单',
        },
      },
      {
        name: 'CommerceRechargeReview',
        path: 'recharges',
        component: () => import('#/views/telegram/commerce/recharges.vue'),
        meta: {
          moduleKey: 'recharge',
          authority: ['commerce.recharges'],
          fullPathKey: false,
          icon: ShoppingCart,
          title: '充值管理',
        },
      },
    ],
  },
];

export default routes;
