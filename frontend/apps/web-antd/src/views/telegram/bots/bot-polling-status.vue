<script setup lang="ts">
import type { TelegramBot } from '#/api/telegram-bots';

import { computed } from 'vue';
import { RouterLink } from 'vue-router';

import { Tag } from 'ant-design-vue';
import dayjs from 'dayjs';

import { useAuthStore } from '#/store';

const props = defineProps<{
  bot: TelegramBot;
  resuming: boolean;
  stale: boolean;
}>();
const auth = useAuthStore();
const states = {
  blocked: ['已阻断', 'warning'],
  error: ['轮询异常', 'error'],
  running: ['轮询中', 'success'],
  stopped: ['已停止', 'default'],
  stopping: ['停止中', 'processing'],
  unknown: ['状态未知', 'default'],
  waiting: ['等待确认', 'processing'],
} as const;
const explanations = new Map([
  ['awaiting_heartbeat', '尚无本次启动的心跳，请检查轮询进程。'],
  ['configuration_changed', '配置已变更，正在等待新配置的轮询结果。'],
  ['credential_rejected', 'Telegram 拒绝了令牌，请由管理员在编辑中替换。'],
  ['credential_unavailable', '令牌不可用，请由管理员在编辑中配置。'],
  ['heartbeat_stale', '心跳已过期，请检查轮询进程。'],
  ['identity_conflict', '机器人身份无效或重复，请由管理员核对令牌。'],
  ['identity_failed', '身份校验失败，请核对令牌与网络。'],
  ['module_disabled', '轮询与投递模块已关闭，请检查'],
  ['operator_stopped', '已保存停止配置。'],
  ['poll_failed', '轮询失败，请核对令牌、网络和轮询进程。'],
  ['starting', '正在等待身份校验与首次拉取成功。'],
  ['status_unavailable', '暂时无法读取状态，请刷新重试。'],
  ['stopping', '正在等待旧轮询退出，请勿重复操作。'],
  ['update_failed', '更新处理失败，请检查轮询进程日志。'],
  ['worker_stopped', '轮询进程已停止，请检查任务监督状态。'],
]);
const checked = computed(() => {
  const timestamp = props.bot.runtime_checked_at;
  return timestamp && dayjs(timestamp).isValid() ? timestamp : undefined;
});
const state = computed(() => {
  const bot = props.bot;
  const value = bot.runtime_state;
  if (props.stale || props.resuming || !value || !Object.hasOwn(states, value))
    return 'unknown';
  if (
    value === 'running' &&
    (!bot.enabled ||
      !bot.credential_configured ||
      !checked.value ||
      bot.runtime_blocking_reason)
  )
    return 'unknown';
  return value;
});
const reason = computed(() =>
  props.stale || props.resuming ? null : props.bot.runtime_blocking_reason,
);
const explanation = computed(() => {
  if (props.resuming) return '正在重新核对轮询状态。';
  if (props.stale) return '刷新失败，请重新核对。';
  if (reason.value)
    return (
      explanations.get(reason.value) ?? '无法确认原因，请刷新或联系管理员。'
    );
  if (state.value === 'unknown') return '缺少有效的单机状态，请刷新核对。';
  if (state.value === 'running') return '身份校验与首次拉取已通过。';
  if (state.value === 'stopping') return '请等待在途请求结束。';
  if (state.value === 'blocked' || state.value === 'error')
    return '请核对配置及轮询进程。';
  return '';
});
</script>

<template>
  <div class="bot-polling">
    <Tag :color="states[state][1]">{{ states[state][0] }}</Tag>
    <div v-if="explanation" class="bot-polling-note">
      {{ explanation }}
      <template v-if="reason === 'module_disabled'">
        <RouterLink
          v-if="auth.can('modules.manage')"
          class="text-primary underline"
          to="/admin/modules"
        >
          模块管理
        </RouterLink>
        <span v-else>模块管理（请联系管理员）</span>
      </template>
    </div>
    <time v-if="checked" class="bot-polling-note" :datetime="checked">
      最近心跳 {{ dayjs(checked).format('MM-DD HH:mm:ss') }}
    </time>
  </div>
</template>

<style scoped>
.bot-polling {
  display: grid;
  gap: 0.25rem;
  justify-items: start;
}

.bot-polling-note {
  font-size: 0.8125rem;
  color: var(--bot-muted, var(--management-secondary));
  overflow-wrap: anywhere;
}
</style>
