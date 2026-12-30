import type { Component } from 'vue';

import { createApp, defineComponent, h } from 'vue';

import { message, StyleProvider } from 'ant-design-vue';
import { vi } from 'vitest';

// 关闭测试中的弹窗动画，避免组件卸载后仍有过渡回调访问已清理的文档。
vi.mock('ant-design-vue', async (importOriginal) => {
  const ant = await importOriginal<typeof import('ant-design-vue')>();
  return {
    ...ant,
    Modal: defineComponent({
      inheritAttrs: false,
      setup(_, { attrs, slots }) {
        return () =>
          h(
            ant.Modal,
            { ...attrs, maskTransitionName: '', transitionName: '' },
            slots,
          );
      },
    }),
  };
});

// 页面交互使用真实组件。样式和过渡由浏览器验收，避免模拟 DOM 重复计算样式。
export function createPageTestApp(page: Component) {
  const app = createApp(() =>
    h(StyleProvider, { mock: 'server' }, () => h(page)),
  );
  app.onUnmount(() => message.destroy());
  return app;
}
