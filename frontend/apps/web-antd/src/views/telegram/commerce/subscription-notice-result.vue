<script setup lang="ts">
import type { SubscriptionNotice } from '#/api/commerce-subscription-group';

import { Tag } from 'ant-design-vue';

import { formatCommerceTime } from './commerce-display';

defineProps<{ notice: null | SubscriptionNotice }>();
const labels = {
  cancelled: '已取消',
  failed: '发送失败',
  pending: '等待发送',
  sending: '发送中',
  sent: 'Telegram 已受理',
  unknown: '结果未知，请先核对群消息',
};
const names = {
  hour: '满一小时',
  initial: '首次提醒',
  summary: '每日汇总',
  test: '测试通知',
};
</script>

<template>
  <div v-if="notice" class="grid gap-1 break-words text-sm">
    <div>
      {{ names[notice.kind] }}
      <Tag :color="notice.status === 'sent' ? 'success' : 'warning'">{{
        labels[notice.status]
      }}</Tag>
    </div>
    <div v-if="notice.detail">{{ notice.detail }}</div>
    <span class="text-xs text-muted-foreground">
      {{ formatCommerceTime(notice.finished_at ?? notice.created_at) }} · 尝试
      {{ notice.attempts }} 次
    </span>
    <span
      v-if="notice.kind === 'test'"
      class="break-all text-xs text-muted-foreground"
      >请求编号 {{ notice.request_id }}</span
    >
  </div>
  <span v-else class="text-muted-foreground">暂无记录</span>
</template>
