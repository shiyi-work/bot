<script lang="ts" setup>
import type { TableColumnsType } from 'ant-design-vue';

import type { PrivateNoticeChannel } from '#/api/private-notices';

import { computed, shallowRef } from 'vue';

import { Alert, Button, Card, Empty, Table } from 'ant-design-vue';
import dayjs from 'dayjs';

import { getPrivateNoticeOverviewApi } from '#/api/private-notices';
import { useAuthStore } from '#/store';

import { useLiveStatus } from '../use-live-status';

const channelNames: Record<PrivateNoticeChannel['channel'], string> = {
  bark: 'Bark',
  email: '邮件',
  pushplus: 'PushPlus',
  webhook: 'Webhook',
};
const columns: TableColumnsType<PrivateNoticeChannel> = [
  {
    customRender: ({ record }) => channelNames[record.channel],
    dataIndex: 'channel',
    title: '渠道',
  },
  { align: 'right', dataIndex: 'enabled', title: '已启用绑定' },
  { align: 'right', dataIndex: 'pending', title: '待投递' },
  { align: 'right', dataIndex: 'sent_24h', title: '近 24 小时成功' },
  { align: 'right', dataIndex: 'failed_24h', title: '近 24 小时失败' },
];

const auth = useAuthStore();
const refresh = shallowRef(0);
const overview = useLiveStatus(
  () => auth.can('settings.manage') && auth.moduleEnabled('private_notices'),
  getPrivateNoticeOverviewApi,
  () => refresh.value,
);
const loading = computed(() => overview.value === undefined);
const failed = computed(() => overview.value === null);
</script>

<template>
  <div class="mt-4">
    <Card :aria-busy="loading">
      <template #title>
        <div class="management-toolbar">
          <h2 class="text-base font-semibold">第三方投递概览</h2>
          <Button :loading="loading" :disabled="loading" @click="refresh++">
            {{ failed ? '重新加载' : '刷新数据' }}
          </Button>
        </div>
      </template>
      <Alert
        v-if="failed"
        message="无法加载私聊通知统计，请重新加载。"
        show-icon
        type="error"
      />
      <template v-else-if="overview">
        <dl class="stats tabular-nums">
          <div>
            <dt>有效授权连接</dt>
            <dd>{{ overview.connections }}</dd>
          </div>
          <div>
            <dt>已开启通知的连接</dt>
            <dd>{{ overview.subscribers }}</dd>
          </div>
          <div>
            <dt>最近成功投递（近 7 天）</dt>
            <dd>
              <time
                v-if="overview.last_delivery_at"
                :datetime="overview.last_delivery_at"
              >
                {{
                  dayjs(overview.last_delivery_at).format(
                    'YYYY-MM-DD HH:mm:ss Z',
                  )
                }}
              </time>
              <span v-else>暂无成功记录</span>
            </dd>
          </div>
        </dl>
        <Table
          :columns="columns"
          :data-source="overview.channels"
          :pagination="false"
          :scroll="{ x: 626 }"
          row-key="channel"
        >
          <template #bodyCell="{ column, text }">
            <strong
              v-if="column.dataIndex === 'failed_24h' && text"
              class="failures"
            >
              {{ text }}
            </strong>
          </template>
          <template #emptyText>
            <Empty description="暂无渠道统计" />
          </template>
        </Table>
        <p class="mt-4 text-sm text-muted-foreground">
          每个连接可启用多个渠道。成功表示渠道已接受请求，设备是否弹出通知取决于客户端设置。
        </p>
      </template>
      <p v-else role="status">正在读取投递统计…</p>
    </Card>

    <Card class="mt-5" title="如何启用秘书模式通知">
      <ol class="list-decimal space-y-3 pl-5 leading-relaxed">
        <li>
          管理员在 @BotFather 中为机器人开启 Secretary
          Mode，确认机器人轮询及通知投递任务正在运行。
        </li>
        <li>
          通过 Bark 接收时请先绑定设备。邮件和 Webhook
          需由管理员在运行设置中配置接收目标，并向用户单独提供绑定码。
        </li>
        <li>
          用户在 Telegram 设置的 Chat Automation
          中连接机器人，选择允许访问的私聊。
        </li>
        <li>
          用户私聊机器人发送 <code>/notify</code>，绑定渠道并测试接收方。
          选择提醒内容后逐个确认开启。之后可用 <code>/notify</code>
          暂停或解绑渠道，也可在 Telegram 中解除连接。
        </li>
        <li>
          用户可通过「通知管理」按钮或 <code>/notifications</code>
          统一开关私聊提醒，也可单独关闭各类 TRON 提醒。
        </li>
      </ol>
    </Card>
  </div>
</template>

<style scoped>
.stats {
  display: flex;
  flex-wrap: wrap;
  gap: 1rem 3rem;
  margin-bottom: 1.5rem;
}

.stats dt {
  color: var(--bot-muted);
}

.stats dd {
  margin: 0.375rem 0 0;
  font-size: 1.125rem;
  font-weight: 600;
}

.failures {
  color: var(--bot-danger);
}

code {
  color: var(--bot-accent);
  overflow-wrap: anywhere;
}
</style>
