<script setup lang="ts">
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { Broadcast } from '#/api/broadcasts';

import { onBeforeUnmount, onMounted, shallowRef, watch } from 'vue';

import {
  Alert,
  Button,
  Card,
  Empty,
  message,
  Popconfirm,
  Table,
  Tag,
} from 'ant-design-vue';
import dayjs from 'dayjs';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { cancelBroadcastApi, getBroadcastsApi } from '#/api/broadcasts';

import { useBotListAutoRefresh } from '../bots/use-bot-list-auto-refresh';
import { useLatestList } from '../use-latest-list';

const props = defineProps<{ bot: number; pendingOnly: boolean }>();
const columns: TableColumnsType<Broadcast> = [
  { title: '群发消息', key: 'content', width: 300 },
  { title: '状态', key: 'status', width: 132 },
  { title: '总数', dataIndex: 'total', align: 'right', width: 75 },
  { title: '待发送', dataIndex: 'pending', align: 'right', width: 86 },
  { title: '发送中', dataIndex: 'sending', align: 'right', width: 86 },
  { title: '已发送', dataIndex: 'sent', align: 'right', width: 86 },
  { title: '失败', dataIndex: 'failed', align: 'right', width: 68 },
  { title: '结果未知', dataIndex: 'unknown', align: 'right', width: 100 },
  { title: '已取消', dataIndex: 'cancelled', align: 'right', width: 86 },
  { title: '操作', key: 'action', width: 100 },
];
const cancelling = shallowRef('');
const warning = shallowRef('');
const {
  clear,
  failure,
  loading,
  items,
  load,
  pagination,
  refresh,
  cancelRefresh,
} = useLatestList(
  async (params, signal) => {
    const page = await getBroadcastsApi(
      { ...params, bot: props.bot },
      signal,
      props.pendingOnly,
    );
    if (page.results.some((item) => item.bot !== props.bot))
      throw new Error('群发记录与当前机器人不匹配');
    return page;
  },
  {
    isInvalidPage: (error) =>
      error instanceof BotApiError && error.status === 404,
  },
);
let disposed = false;

async function cancel(row: Broadcast) {
  if (loading.value || cancelling.value || row.bot !== props.bot || disposed)
    return;
  cancelling.value = row.request_id;
  warning.value = '';
  try {
    const result = await cancelBroadcastApi(row);
    if (disposed) return;
    if (result.request_id !== row.request_id || result.bot !== row.bot)
      throw new Error('取消回执与群发批次不匹配');
    if (!result.cancelled_at) {
      message.success('任务已结束，无需取消。');
    } else if (result.sending) {
      message.success('已停止后续重试，已发出的请求仍可能送达。');
    } else {
      message.success('已取消剩余发送。');
    }
  } catch (error) {
    if (disposed) return;
    warning.value = botApiErrorMessage(
      error,
      '无法确认取消结果，请核对最新记录。',
    );
  } finally {
    cancelling.value = '';
    if (!disposed) await load();
  }
}

function showLatest() {
  pagination.page = 1;
  warning.value = '';
  return load();
}

function changePage(next: TablePaginationConfig) {
  pagination.page = next.current ?? 1;
  pagination.pageSize = next.pageSize ?? 20;
  load();
}

useBotListAutoRefresh(async () => {
  if (items.value.some((item) => item.pending || item.sending)) await refresh();
}, cancelRefresh);

watch(
  () => props.pendingOnly,
  () => {
    // 切换范围时丢弃旧列表，保留已提交的取消请求，回执后再刷新当前范围。
    clear();
    pagination.pageSize = 20;
    void showLatest();
  },
);
onMounted(load);
onBeforeUnmount(() => {
  disposed = true;
  clear();
});
defineExpose({ showLatest });
</script>

<template>
  <Card class="mt-5">
    <template #title>
      <div class="management-toolbar">
        <h2 class="text-base font-semibold">
          {{ pendingOnly ? '可取消的群发' : '发送记录' }}
        </h2>
        <Button :loading="loading" @click="load">刷新记录</Button>
      </div>
    </template>
    <Alert
      v-if="warning"
      class="mb-3"
      type="warning"
      :message="warning"
      show-icon
    />
    <Alert
      v-if="failure"
      type="error"
      message="无法获取发送记录，请刷新记录。"
      show-icon
    />
    <Table
      v-else
      :columns="columns"
      :data-source="items"
      :loading="loading"
      :pagination="{
        current: pagination.page,
        pageSize: pagination.pageSize,
        total: pagination.total,
        showSizeChanger: true,
        hideOnSinglePage: true,
      }"
      :scroll="{ x: 1119 }"
      row-key="request_id"
      @change="changePage"
    >
      <template #bodyCell="{ column, record }">
        <template v-if="column.key === 'content'">
          <details>
            <summary class="cursor-pointer">
              {{ Array.from(String(record.text)).slice(0, 38).join('')
              }}{{ Array.from(String(record.text)).length > 38 ? '…' : '' }}
            </summary>
            <div class="my-2 whitespace-pre-wrap">{{ record.text }}</div>
          </details>
          <div class="mt-1 text-xs text-muted-foreground">
            {{ dayjs(record.created_at).format('YYYY-MM-DD HH:mm:ss') }} · ID
            {{ record.telegram_bot_id }}
          </div>
        </template>
        <template v-else-if="column.key === 'status'">
          <Tag v-if="record.cancelled_at && record.sending">已停止重试</Tag>
          <Tag v-else-if="record.cancelled_at && record.cancelled">已取消</Tag>
          <Tag
            v-else-if="
              record.pending &&
              record.retry_at &&
              dayjs(record.retry_at).isAfter(dayjs())
            "
            color="orange"
          >
            等待重试
          </Tag>
          <Tag
            v-else-if="
              record.sending ||
              (record.pending && record.total !== record.pending)
            "
            color="processing"
          >
            发送中
          </Tag>
          <Tag v-else-if="record.pending" color="processing">排队中</Tag>
          <Tag v-else-if="record.sent === record.total" color="success">
            全部已发送
          </Tag>
          <Tag v-else color="orange">已结束</Tag>
        </template>
        <template v-else-if="column.key === 'action'">
          <Popconfirm
            v-if="(record.pending || record.sending) && !record.cancelled_at"
            :title="
              record.pending
                ? '取消剩余发送？已发送及发送中的消息无法撤回。'
                : '停止后续重试？已发出的请求仍可能送达。'
            "
            :ok-text="record.pending ? '确认取消' : '确认停止'"
            cancel-text="返回"
            @confirm="cancel(record as Broadcast)"
          >
            <Button
              danger
              type="link"
              size="small"
              :disabled="loading || !!cancelling"
              :loading="cancelling === record.request_id"
            >
              {{ record.pending ? '取消剩余' : '停止重试' }}
            </Button>
          </Popconfirm>
          <span v-else>—</span>
        </template>
      </template>
      <template #emptyText>
        <Empty
          :description="
            pendingOnly
              ? '这台机器人没有待取消的群发'
              : '这台机器人暂无群发记录'
          "
        />
      </template>
    </Table>
    <p class="mt-4 text-sm text-muted-foreground">
      发送期间每 10 秒自动刷新。已发送表示 Telegram
      已受理，结果未知的消息不会自动重发。
    </p>
    <details class="mt-2 text-sm text-muted-foreground">
      <summary class="cursor-pointer">任务一直排队？</summary>
      请确认机器人已启用，并在模块管理检查轮询和消息投递进程。
      恢复投递前，请核对积压消息并取消已过时的内容。
    </details>
  </Card>
</template>

<style scoped>
details {
  overflow-wrap: anywhere;
}
</style>
