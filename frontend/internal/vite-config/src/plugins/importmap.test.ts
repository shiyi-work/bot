import type { IndexHtmlTransformContext } from 'vite';

import { runInNewContext } from 'node:vm';

import { expect, it, vi } from 'vitest';

import { viteImportMapPlugin } from './importmap';

vi.mock('@jspm/generator', () => ({
  Generator: class {
    getMap() {
      return { imports: { app: '/app.js?q=</script>' } };
    }
  },
}));

async function transform(html: string) {
  const [external, , inject] = await viteImportMapPlugin();
  const configure = external?.config as (
    config: object,
    env: { command: string },
  ) => Promise<void>;
  const hook = inject?.transformIndexHtml as {
    handler: (input: string, context: IndexHtmlTransformContext) => Promise<{
      html: string;
      tags: { children: string }[];
    }>;
  };
  await configure({}, { command: 'build' });
  return hook.handler(html, { filename: 'index.html', path: '/' });
}

it('按顺序转换多个外部模块并保留各自的属性，跳过普通与内联脚本', async () => {
  const { html } = await transform(`
    <head><script nonce="abc" type="module" src="/one.js" crossorigin></script></head>
    <body>
      <script src="/classic.js"></script>
      <script type="module">const inline = 1;</script>
      <script type="MODULE" src="/two.js" data-entry="two"></script>
      <main></main>
    </body>
  `);
  expect(html).toContain('<script src="/classic.js"></script>');
  expect(html).toMatch(/<script type="module">const inline\s*=\s*1;?<\/script>/);
  expect(html).toContain('<script nonce="abc">');
  expect(html).toContain('<script data-entry="two">');
  expect(html).not.toContain('crossorigin');
  expect(html.match(/\/(?:one|two)\.js/g)).toEqual(['/one.js', '/two.js']);
  expect(html.indexOf('/one.js')).toBeGreaterThan(html.indexOf('</main>'));
});

it('没有有效入口时不向模板、内联脚本或空地址注入引导脚本', async () => {
  const input = `<template><script type="module" src="inert.js"></script></template>
    <script type="module">import './inline.js';</script>
    <script type="module" src=" "></script>`;
  const { html } = await transform(input);
  expect(html).not.toContain('importShim');
  expect(html).toContain('src="inert.js"');
  expect(html).toContain('./inline.js');
});

it('入口和导入映射中的引号、实体与结束标签按字符串序列化', async () => {
  const { html, tags } = await transform(
    '<script type="module" src="/main.js?a=&quot;&amp;b=&lt;/script&gt;"></script>',
  );
  expect(html.match(/<\/script>/g)).toHaveLength(1);
  const source = html.match(/<script>([\s\S]*?)<\/script>/)?.[1];
  if (!source) throw new Error('缺少入口脚本');
  const importShim = vi.fn();
  runInNewContext(source, { HTMLScriptElement: {}, self: { importShim } });
  expect(importShim).toHaveBeenCalledWith('/main.js?a="&b=</script>');
  const map = tags[0]?.children ?? '';
  expect(map).not.toContain('</script>');
  expect(JSON.parse(map)).toEqual({ imports: { app: '/app.js?q=</script>' } });
});
