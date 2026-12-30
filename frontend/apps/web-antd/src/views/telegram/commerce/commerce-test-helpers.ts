import { nextTick } from 'vue';

import { vi } from 'vitest';

export function button(label: string) {
  return [...document.querySelectorAll('button')].find(
    (node) => node.textContent?.replaceAll(/\s+/gu, '') === label,
  );
}

export async function click(label: string) {
  const element = await vi.waitFor(() => {
    const result = button(label);
    if (!result || result.disabled) throw new Error(`按钮不可用 ${label}`);
    return result;
  });
  element.click();
  await nextTick();
}

export async function input(label: string, text: string) {
  const element = document.querySelector<HTMLInputElement>(
    `input[aria-label="${label}"]`,
  );
  if (!element) throw new Error(`找不到输入框 ${label}`);
  element.value = text;
  element.dispatchEvent(new Event('input', { bubbles: true }));
  await nextTick();
}

export async function choose(label: string, text: string) {
  const trigger = document
    .querySelector(`[aria-label="${label}"]`)
    ?.closest('.ant-select')
    ?.querySelector('.ant-select-selector');
  if (!trigger) throw new Error(`找不到筛选项 ${label}`);
  trigger.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }));
  await nextTick();
  const option = await vi.waitFor(() => {
    const option = [
      ...document.querySelectorAll<HTMLElement>('.ant-select-item-option'),
    ].find((node) => node.textContent?.trim() === text);
    if (!option) throw new Error(`找不到选项 ${text}`);
    return option;
  });
  option.click();
  await nextTick();
}

// 显式控制模拟请求的返回顺序，兼容没有 Promise.withResolvers 的 Node 版本。
export function pendingRequest<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<T>((accept, fail) => {
    resolve = accept;
    reject = fail;
  });
  return { promise, reject, resolve };
}
