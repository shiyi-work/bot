import Vue from '@vitejs/plugin-vue';
import VueJsx from '@vitejs/plugin-vue-jsx';
import { configDefaults, defineConfig } from 'vitest/config';

// 这些页面测试需要在模拟 DOM 中多次挂载表单、打开弹窗和回读列表。
// 单步 waitFor 和普通单元测试保留默认时限，单个用例显式指定的时限优先。
const pageTests = [
  'apps/web-antd/src/views/telegram/{broadcasts,buttons,commerce,private-notices,settings,staff}/*.test.ts',
  'apps/web-antd/src/views/telegram/bots/bot-list.test.ts',
];

export default defineConfig({
  plugins: [Vue(), VueJsx()],
  test: {
    environment: 'happy-dom',
    environmentOptions: {
      happyDOM: {
        settings: {
          // happy-dom v20 及以上版本出于安全考虑默认禁用 JavaScript 求值。
          // 将脚本加载被禁用的情况视为成功，以保持测试行为一致。
          handleDisabledFileLoadingAsSuccess: true,
        },
      },
    },
    exclude: [
      ...configDefaults.exclude,
      '**/e2e/**',
      '**/dist/**',
      '**/.{idea,git,cache,output,temp}/**',
      '**/node_modules/**',
      '**/{stylelint,eslint}.config.*',
      '**/{oxfmt,oxlint}.config.*',
    ],
    projects: [
      { extends: true, test: { exclude: pageTests, name: 'unit' } },
      {
        extends: true,
        test: {
          include: pageTests,
          name: 'telegram-pages',
          testTimeout: 15_000,
        },
      },
    ],
  },
});
