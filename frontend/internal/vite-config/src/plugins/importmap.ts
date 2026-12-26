/**
 * 参考 https://github.com/jspm/vite-plugin-jspm，调整为需要的功能
 */
import type { GeneratorOptions } from '@jspm/generator';
import type { DefaultTreeAdapterTypes } from 'parse5';
import type { Plugin } from 'vite';

import { Generator } from '@jspm/generator';
import { minify } from 'html-minifier-terser';
import { defaultTreeAdapter, html as htmlSpec, parse, serialize } from 'parse5';

const DEFAULT_PROVIDER = 'jspm.io';

type pluginOptions = GeneratorOptions & {
  debug?: boolean;
  defaultProvider?: 'esm.sh' | 'jsdelivr' | 'jspm.io';
  importmap?: Array<{ name: string; range?: string }>;
};

// async function getLatestVersionOfShims() {
//   const result = await fetch('https://ga.jspm.io/npm:es-module-shims');
//   const version = result.text();
//   return version;
// }

async function getShimsUrl(provide: string) {
  // const version = await getLatestVersionOfShims();
  const version = '1.10.0';

  const shimsSubpath = `dist/es-module-shims.js`;
  const providerShimsMap: Record<string, string> = {
    'esm.sh': `https://esm.sh/es-module-shims@${version}/${shimsSubpath}`,
    // unpkg: `https://unpkg.com/es-module-shims@${version}/${shimsSubpath}`,
    jsdelivr: `https://cdn.jsdelivr.net/npm/es-module-shims@${version}/${shimsSubpath}`,

    // 下面两个CDN不稳定，暂时不用
    'jspm.io': `https://ga.jspm.io/npm:es-module-shims@${version}/${shimsSubpath}`,
  };

  return providerShimsMap[provide] || providerShimsMap[DEFAULT_PROVIDER];
}

let generator: Generator;

async function viteImportMapPlugin(
  pluginOptions?: pluginOptions,
): Promise<Plugin[]> {
  const { importmap } = pluginOptions || {};

  let isSSR = false;
  let isBuild = false;
  let installed = false;
  let installError: Error | null = null;

  const options: pluginOptions = Object.assign(
    {},
    {
      debug: false,
      defaultProvider: 'jspm.io',
      env: ['production', 'browser', 'module'],
      importmap: [],
    },
    pluginOptions,
  );

  generator = new Generator({
    ...options,
    baseUrl: process.cwd(),
  });

  if (options?.debug) {
    (async () => {
      for await (const { message, type } of generator.logStream()) {
        console.log(`${type}: ${message}`);
      }
    })();
  }

  const imports = options.inputMap?.imports ?? {};
  const scopes = options.inputMap?.scopes ?? {};
  const firstLayerKeys = Object.keys(scopes);
  const inputMapScopes: string[] = [];
  firstLayerKeys.forEach((key) => {
    inputMapScopes.push(...Object.keys(scopes[key] || {}));
  });
  const inputMapImports = Object.keys(imports);

  const allDepNames: string[] = [
    ...(importmap?.map((item) => item.name) || []),
    ...inputMapImports,
    ...inputMapScopes,
  ];
  const depNames = new Set<string>(allDepNames);

  const installDeps = importmap?.map((item) => ({
    range: item.range,
    target: item.name,
  }));

  return [
    {
      async config(_, { command, isSsrBuild }) {
        isBuild = command === 'build';
        isSSR = !!isSsrBuild;
      },
      enforce: 'pre',
      name: 'importmap:external',
      resolveId(id) {
        if (isSSR || !isBuild) {
          return null;
        }

        if (!depNames.has(id)) {
          return null;
        }
        return { external: true, id };
      },
    },
    {
      enforce: 'post',
      name: 'importmap:install',
      async resolveId() {
        if (isSSR || !isBuild || installed) {
          return null;
        }
        try {
          installed = true;
          await Promise.allSettled(
            (installDeps || []).map((dep) => generator.install(dep)),
          );
        } catch (error: any) {
          installError = error;
          installed = false;
        }
        return null;
      },
    },
    {
      buildEnd() {
        // 未生成importmap时，抛出错误，防止被turbo缓存
        if (!installed && !isSSR) {
          installError && console.error(installError);
          throw new Error('Importmap installation failed.');
        }
      },
      enforce: 'post',
      name: 'importmap:html',
      transformIndexHtml: {
        async handler(html) {
          if (isSSR || !isBuild) {
            return html;
          }

          const importmapJson = generator.getMap();

          if (!importmapJson) {
            return html;
          }

          const esModuleShimsSrc = await getShimsUrl(
            options.defaultProvider || DEFAULT_PROVIDER,
          );

          const resultHtml = injectShimsToHtml(html, esModuleShimsSrc || '');
          html = await minify(resultHtml, {
            collapseWhitespace: true,
            minifyCSS: true,
            minifyJS: true,
            removeComments: false,
          });

          return {
            html,
            tags: [
              {
                attrs: {
                  type: 'importmap',
                },
                injectTo: 'head-prepend',
                tag: 'script',
                children: scriptJson(importmapJson),
              },
            ],
          };
        },
        order: 'post',
      },
    },
  ];
}

// script 的内容按原始文本解析，JSON 字符串中的尖括号不能提前结束标签。
function scriptJson(value: unknown) {
  return JSON.stringify(value).replaceAll('<', '\\u003c');
}

function injectShimsToHtml(html: string, esModuleShimUrl: string) {
  const document = parse(html);
  const pending = [...document.childNodes];
  const entries: DefaultTreeAdapterTypes.Element[] = [];
  let body: DefaultTreeAdapterTypes.Element | undefined;

  while (pending.length > 0) {
    const node = pending.pop();
    if (!node || !defaultTreeAdapter.isElementNode(node)) continue;
    pending.push(...node.childNodes);
    if (node.namespaceURI !== htmlSpec.NS.HTML) continue;
    if (node.tagName === 'body') body = node;
    if (node.tagName !== 'script') continue;
    const type = node.attrs.find((attr) => attr.name === 'type')?.value;
    const src = node.attrs.find((attr) => attr.name === 'src')?.value;
    if (type?.trim().toLowerCase() !== 'module' || !src?.trim()) continue;

    node.attrs = node.attrs.filter(
      ({ name }) => !['type', 'src', 'crossorigin'].includes(name),
    );
    node.childNodes = [];
    defaultTreeAdapter.insertText(node, entryScript(src, esModuleShimUrl));
    entries.push(node);
  }

  if (!body || entries.length === 0) return html;
  // 栈按文档逆序遍历，恢复入口顺序后移至正文末尾，保留各自的 nonce 等属性。
  for (const node of entries.toReversed()) {
    defaultTreeAdapter.detachNode(node);
    defaultTreeAdapter.appendChild(body, node);
  }
  return serialize(document);
}

function entryScript(entry: string, shimUrl: string) {
  // 多个入口共享一次加载，避免重复安装或相互覆盖 importShim。
  return `(() => {
    const entry = ${scriptJson(entry)};
    if (HTMLScriptElement.supports && HTMLScriptElement.supports('importmap')) {
      import(entry);
      return;
    }
    if (typeof self.importShim !== 'function') {
      const script = document.createElement('script');
      const ready = new Promise((resolve, reject) => {
        script.onload = () => {
          if (typeof self.importShim === 'function' && self.importShim !== proxy) {
            resolve(self.importShim);
          } else {
            reject(new Error('No importShim found: ' + script.src));
          }
        };
        script.onerror = reject;
      });
      const proxy = (...args) => ready.then(shim => shim(...args));
      self.importShim = proxy;
      script.src = ${scriptJson(shimUrl)};
      script.crossOrigin = 'anonymous';
      document.head.appendChild(script);
    }
    self.importShim(entry);
  })();`;
}

export { viteImportMapPlugin };
