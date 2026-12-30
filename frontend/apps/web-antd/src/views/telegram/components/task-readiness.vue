<script setup lang="ts">
import { computed, shallowRef, watch } from 'vue';

import { Button, Tag } from 'ant-design-vue';

import { getRuntimeStatusApi } from '#/api/runtime-status';
import { useAuthStore } from '#/store';

import { useLiveStatus } from '../use-live-status';

const props = defineProps<{ service: 'broadcast' | 'recharge' }>();
const emit = defineEmits<{ blocked: [value: boolean] }>();
const auth = useAuthStore();
const allowed = computed(() => auth.can('settings.manage'));
const refresh = shallowRef(0);
const status = useLiveStatus(
  () => allowed.value,
  getRuntimeStatusApi,
  () => refresh.value,
);
const isMessage = computed(() => props.service === 'broadcast');
const ready = computed(() =>
  isMessage.value
    ? status.value?.broadcast_ready
    : status.value?.recharge_ready,
);
const title = computed(() => {
  const label = isMessage.value ? '消息投递' : '链上充值核验';
  if (ready.value === true) return `${label}已就绪`;
  if (ready.value === false) return `${label}未就绪`;
  return status.value === undefined
    ? '正在核对运行状态…'
    : `无法确认${label}状态`;
});

// 只限制新提交。切换账号或页面时清除旧结果，历史和原凭证核对始终可用。
watch(
  [allowed, ready],
  ([canRead, available]) => emit('blocked', canRead && available !== true),
  { immediate: true },
);
</script>

<template>
  <div
    v-if="allowed"
    class="management-toolbar-actions text-sm text-muted-foreground"
  >
    <Tag
      :color="ready ? 'success' : status === undefined ? 'default' : 'warning'"
      role="status"
    >
      {{ title }}
    </Tag>
    <span v-if="ready !== true && status !== undefined">
      {{
        isMessage
          ? '请先检查 Telegram 网络和消息投递进程，仍可核对历史并取消待发消息。'
          : '请核对 TRON 网络、扫块与到账核验进程。仍可查单和管理站内充值码。'
      }}
    </span>
    <Button
      v-if="ready !== true && status !== undefined"
      type="link"
      size="small"
      @click="refresh++"
    >
      刷新运行状态
    </Button>
  </div>
</template>
