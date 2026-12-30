<script lang="ts" setup>
import type { NetworkOption, NetworkOptionKey } from '#/api/network-options';

import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  shallowRef,
  watch,
} from 'vue';

import { Alert, Button, Card, Spin, Tag } from 'ant-design-vue';

import { BotApiError } from '#/api/bot-api-error';
import { getNetworkOptionsApi } from '#/api/network-options';
import { useAuthStore } from '#/store';

import NetworkOptionEditor from './network-option-editor.vue';

const emit = defineEmits<{ saved: [] }>();

const auth = useAuthStore();
// 与页面一起停用，避免缓存期间更换账号时创建新的活动实例。
// 从同一份会话核对权限和人员，不能沿用父组件上一次渲染的权限。
const viewer = computed(() => {
  const session = auth.session;
  return session?.authenticated &&
    session.can_manage_network_options &&
    auth.can('settings.manage')
    ? session.user?.id
    : undefined;
});
const labels = {
  pending: 'TRON 待打包交易池',
  smtp: 'SMTP 邮件服务器',
  email: '邮件接收目标',
  webhook: 'Webhook 接收目标',
} satisfies Record<NetworkOptionKey, string>;
const options = shallowRef<NetworkOption[]>([]);
const editing = shallowRef<NetworkOption>();
const loading = shallowRef(false);
const failure = shallowRef('');
const success = shallowRef('');
const active = shallowRef(true);
let controller: AbortController | undefined;

function summary(item: NetworkOption) {
  if (item.invalid) return '原配置无法读取，请完整替换或清除。';
  switch (item.key) {
    case 'pending': {
      return item.url_configured
        ? `已保存节点 · ${item.api_key_configured ? '已配置专用密钥' : '未配置专用密钥'}`
        : '用于提前发现交易池中的冻结线索。';
    }
    case 'smtp': {
      return item.configured
        ? `${item.host} · 端口 ${item.port}`
        : '通过 TLS 发送秘书模式邮件通知。';
    }
    default: {
      return item.count
        ? `已保存 ${item.count} 个接收目标`
        : '用户通过绑定码在机器人私聊中授权接收通知。';
    }
  }
}

async function reload() {
  controller?.abort();
  editing.value = undefined;
  options.value = [];
  failure.value = '';
  success.value = '';
  loading.value = false;
  if (!active.value || !viewer.value) return;
  const request = new AbortController();
  controller = request;
  loading.value = true;
  try {
    const entries = await getNetworkOptionsApi(request.signal);
    if (!request.signal.aborted) options.value = entries;
  } catch (error) {
    if (request.signal.aborted) return;
    failure.value =
      error instanceof BotApiError && [401, 403].includes(error.status ?? 0)
        ? '当前会话没有管理网络参数的权限，请重新登录并核对权限。'
        : '无法读取网络参数，请稍后重试。';
  } finally {
    if (!request.signal.aborted) loading.value = false;
  }
}

function saved(updated: NetworkOption) {
  if (editing.value?.key !== updated.key || !viewer.value) return;
  options.value = options.value.map((row) =>
    row.key === updated.key ? updated : row,
  );
  editing.value = undefined;
  success.value =
    labels[updated.key] + (updated.configured ? '已保存。' : '已清除。');
  emit('saved');
}

watch([viewer, active], reload, { immediate: true, flush: 'sync' });
onActivated(() => {
  active.value = true;
});
onDeactivated(() => {
  active.value = false;
});
onBeforeUnmount(() => controller?.abort());
</script>

<template>
  <Card v-if="viewer" title="节点与通知参数" :aria-busy="loading">
    <template #extra>
      <Button :disabled="loading || !!editing" @click="reload">刷新参数</Button>
    </template>
    <p class="option-note">
      保存后供后续请求使用。接收通知仍需用户授权，已保存的敏感值不会回显。
    </p>
    <Alert
      v-if="failure"
      class="mt-3"
      type="error"
      show-icon
      :message="failure"
    />
    <p v-if="success" class="mt-3" role="status">{{ success }}</p>
    <Spin :spinning="loading">
      <div v-for="item in options" :key="item.key" class="option-row">
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <h3 class="font-semibold">{{ labels[item.key] }}</h3>
            <Tag
              :color="
                item.invalid
                  ? 'warning'
                  : item.configured
                    ? 'success'
                    : 'default'
              "
            >
              {{
                item.invalid ? '需修复' : item.configured ? '已配置' : '未配置'
              }}
            </Tag>
            <span
              v-if="item.source === 'environment' && item.configured"
              class="option-note"
            >
              来自原部署
            </span>
          </div>
          <p class="option-note">{{ summary(item) }}</p>
        </div>
        <Button
          :aria-label="`编辑${labels[item.key]}`"
          :disabled="!!editing"
          @click="
            editing = item;
            success = '';
          "
          >编辑</Button
        >
      </div>
    </Spin>
    <NetworkOptionEditor
      v-if="editing"
      :key="viewer + editing.key"
      :option="editing"
      :title="labels[editing.key]"
      @close="editing = undefined"
      @reload="reload"
      @saved="saved"
    />
  </Card>
</template>

<style scoped>
.option-row {
  display: flex;
  gap: 1rem;
  align-items: center;
  justify-content: space-between;
  padding-block: 1rem;
  border-block-start: 1px solid var(--bot-border, var(--management-divider));
}

.option-row:first-child {
  margin-block-start: 1rem;
}

.option-row:last-child {
  padding-block-end: 0;
}

.option-note {
  margin: 0.25rem 0 0;
  font-size: 0.8125rem;
  color: var(--bot-muted, var(--management-secondary));
  overflow-wrap: anywhere;
}
</style>
