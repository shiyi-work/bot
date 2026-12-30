<script lang="ts" setup>
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { TelegramBot } from '#/api/telegram-bots';

import { computed, onMounted, shallowRef, useTemplateRef } from 'vue';

import { MessageSquareCode, Plus, RotateCw } from '@vben/icons';

import { useMediaQuery } from '@vueuse/core';
import {
  Alert,
  Button,
  Card,
  Input,
  message,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
} from 'ant-design-vue';
import dayjs from 'dayjs';

import { botApiErrorMessage } from '#/api/bot-api-error';
import {
  cloneTelegramBotApi,
  deleteTelegramBotApi,
  getTelegramBotsApi,
} from '#/api/telegram-bots';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import { useLatestList } from '../use-latest-list';
import BotEditorModal from './bot-editor-modal.vue';
import BotPollingStatus from './bot-polling-status.vue';
import { tokenStatus } from './credential-status';
import { useBotEnabled } from './use-bot-enabled';
import { useBotListAutoRefresh } from './use-bot-list-auto-refresh';

const auth = useAuthStore();
const editorModal = useTemplateRef('editorModal');
const keyword = shallowRef('');
const appliedKeyword = shallowRef('');
const enabledFilter = shallowRef<'disabled' | 'enabled'>();
const {
  cancelRefresh,
  failure,
  items,
  load: loadData,
  loading,
  pagination,
  refresh,
} = useLatestList(
  (params, signal) =>
    getTelegramBotsApi(
      {
        ...params,
        enabled: enabledFilter.value
          ? enabledFilter.value === 'enabled'
          : undefined,
        search: appliedKeyword.value,
      },
      { pageHandlesError: true, signal },
    ),
  {
    reportRefreshErrors: true,
    retainOnError: true,
  },
);
const { toggleBotEnabled, updatingEnabledIds } = useBotEnabled(
  refreshUpdatedBot,
  loadData,
);

const wide = useMediaQuery('(min-width: 1024px)');
const columns = computed<TableColumnsType<TelegramBot>>(() => [
  {
    title: '机器人',
    dataIndex: 'name',
    key: 'name',
    fixed: wide.value ? 'left' : undefined,
    width: 220,
  },
  { title: '启停配置', dataIndex: 'enabled', key: 'enabled', width: 108 },
  { title: '实际轮询', key: 'runtime', width: 238 },
  {
    title: '令牌来源',
    dataIndex: 'credential_configured',
    key: 'credential_configured',
    width: 126,
  },
  {
    title: 'Telegram ID',
    dataIndex: 'telegram_id',
    key: 'telegram_id',
    width: 148,
  },
  ...(auth.moduleEnabled('welcome')
    ? [
        {
          title: '欢迎消息',
          dataIndex: 'welcome_enabled',
          key: 'welcome_enabled',
          width: 96,
        },
      ]
    : []),
  ...(auth.moduleEnabled('clone')
    ? [
        {
          title: '克隆权限',
          dataIndex: 'clone_enabled',
          key: 'clone_enabled',
          width: 96,
        },
      ]
    : []),
  {
    title: '按钮数',
    dataIndex: 'button_count',
    key: 'button_count',
    width: 76,
  },
  { title: '更新时间', dataIndex: 'updated_at', key: 'updated_at', width: 164 },
  {
    title: '操作',
    key: 'actions',
    fixed: wide.value ? 'right' : undefined,
    width: 228,
  },
]);

function asTelegramBot(record: unknown) {
  return record as TelegramBot;
}

async function refreshUpdatedBot(updated: TelegramBot) {
  if (
    enabledFilter.value &&
    (enabledFilter.value === 'enabled') !== updated.enabled
  ) {
    const currentlyVisible = items.value.some((item) => item.id === updated.id);
    items.value = items.value.filter((item) => item.id !== updated.id);
    if (currentlyVisible && items.value.length === 0 && pagination.page > 1) {
      pagination.page -= 1;
    }
  } else {
    items.value = items.value.map((item) =>
      item.id === updated.id ? updated : item,
    );
  }
  await loadData();
}

async function removeBot(id: number) {
  try {
    await deleteTelegramBotApi(id);
    message.success('机器人已删除');
    if (
      items.value.length === 1 &&
      items.value[0]?.id === id &&
      pagination.page > 1
    ) {
      pagination.page -= 1;
    }
    await loadData();
  } catch {
    // 请求拦截器已显示删除失败。
  }
}

async function cloneBot(id: number) {
  if (!auth.moduleEnabled('clone')) return;
  try {
    await cloneTelegramBotApi(id, { billing_plan: 'standard' });
    message.success('机器人已克隆，默认停用且未复制令牌配置');
    await loadData();
  } catch {
    // 请求拦截器已显示克隆失败。
  }
}

function search() {
  appliedKeyword.value = keyword.value.trim();
  pagination.page = 1;
  loadData();
}

function resetFilters() {
  keyword.value = '';
  enabledFilter.value = undefined;
  search();
}

function handleTableChange(next: TablePaginationConfig) {
  pagination.page = next.current || 1;
  pagination.pageSize = next.pageSize || 20;
  loadData();
}

function formatDate(value: string) {
  return dayjs(value).format('YYYY-MM-DD HH:mm:ss');
}

onMounted(loadData);
const resuming = useBotListAutoRefresh(refresh, cancelRefresh);
</script>

<template>
  <ManagementPage
    :description="
      auth.can('bots.manage')
        ? '管理机器人令牌和启停配置。实际轮询按每台机器人的心跳单独显示。'
        : '管理名称和启停配置。令牌由管理员维护，实际轮询按单机心跳显示。'
    "
    title="机器人管理"
  >
    <Card class="bot-directory">
      <template #title>
        <div class="management-toolbar">
          <h2 class="text-base font-semibold">机器人列表</h2>
          <Button
            v-if="auth.can('bots.manage')"
            type="primary"
            @click="editorModal?.open()"
          >
            <template #icon><Plus :size="15" aria-hidden="true" /></template>
            新增机器人
          </Button>
        </div>
      </template>

      <div class="management-toolbar bot-directory-filters">
        <div class="management-toolbar-actions">
          <Input.Search
            v-model:value="keyword"
            allow-clear
            enter-button="搜索"
            placeholder="搜索名称、用户名或 Telegram ID"
            aria-label="搜索机器人"
            class="management-search"
            @search="search"
          />
          <Select
            v-model:value="enabledFilter"
            allow-clear
            aria-label="按机器人启停配置筛选"
            placeholder="启停配置"
            style="width: 130px"
            @change="search"
          >
            <Select.Option value="enabled">配置启动</Select.Option>
            <Select.Option value="disabled">配置停止</Select.Option>
          </Select>
          <Button @click="resetFilters">重置</Button>
          <Button :loading="loading" @click="loadData">
            <template v-if="!loading" #icon>
              <RotateCw :size="14" aria-hidden="true" />
            </template>
            刷新
          </Button>
        </div>
      </div>

      <Alert
        v-if="failure"
        class="mb-3"
        :description="
          [
            botApiErrorMessage(failure.cause, ''),
            items.length > 0
              ? '记录可能已过期，刷新后方可启动，仍可停止。'
              : '请点击刷新重试。',
          ].join(' ')
        "
        message="加载机器人列表失败"
        show-icon
        type="error"
      />

      <Table
        v-if="!failure || items.length > 0"
        :columns="columns"
        :data-source="items"
        :loading="loading"
        :pagination="{
          current: pagination.page,
          pageSize: pagination.pageSize,
          total: pagination.total,
          showSizeChanger: true,
          showTotal: (total: number) => `共 ${total} 条`,
        }"
        row-key="id"
        :scroll="{ x: 'max-content' }"
        sticky
        @change="handleTableChange"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'name'">
            <div class="bot-identity">
              <span class="bot-identity-icon">
                <MessageSquareCode :size="16" aria-hidden="true" />
              </span>
              <span class="bot-identity-text">
                <strong :title="record.telegram_name || record.name">
                  {{ record.telegram_name || record.name }}
                </strong>
                <span v-if="record.username" :title="`@${record.username}`">
                  @{{ record.username }}
                </span>
                <span
                  v-if="
                    record.telegram_name && record.telegram_name !== record.name
                  "
                  :title="`本地名称 ${record.name}`"
                >
                  本地名称 {{ record.name }}
                </span>
              </span>
            </div>
          </template>
          <template v-else-if="column.key === 'telegram_id'">
            <span class="bot-id">{{ record.telegram_id ?? '—' }}</span>
          </template>
          <template v-else-if="column.key === 'credential_configured'">
            <Tag :color="record.credential_configured ? 'success' : 'warning'">
              {{
                tokenStatus(
                  record.credential_configured,
                  record.credential_source,
                )
              }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'enabled'">
            <span class="bot-state" :class="{ 'bot-state-on': record.enabled }">
              {{ record.enabled ? '配置启动' : '配置停止' }}
            </span>
          </template>
          <template v-else-if="column.key === 'runtime'">
            <BotPollingStatus
              :bot="asTelegramBot(record)"
              :stale="!!failure"
              :resuming="resuming"
            />
          </template>
          <template v-else-if="column.key === 'welcome_enabled'">
            <Tag :color="record.welcome_enabled ? 'processing' : 'default'">
              {{ record.welcome_enabled ? '发送' : '关闭' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'clone_enabled'">
            <Tag :color="record.clone_enabled ? 'processing' : 'default'">
              {{ record.clone_enabled ? '允许' : '禁止' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'button_count'">
            {{ record.button_count }}
          </template>
          <template v-else-if="column.key === 'updated_at'">
            <time class="bot-id" :datetime="record.updated_at">
              {{ formatDate(record.updated_at) }}
            </time>
          </template>
          <template v-else-if="column.key === 'actions'">
            <Space :size="0">
              <Button
                v-if="auth.can('bots.operate')"
                :danger="record.enabled"
                :disabled="!!failure && !record.enabled"
                :loading="updatingEnabledIds.has(record.id)"
                size="small"
                type="link"
                @click="toggleBotEnabled(asTelegramBot(record))"
              >
                {{ record.enabled ? '停止' : '启动' }}
              </Button>
              <Button
                v-if="auth.can('bots.operate')"
                :disabled="updatingEnabledIds.has(record.id)"
                size="small"
                type="link"
                @click="editorModal?.open(asTelegramBot(record))"
              >
                编辑
              </Button>
              <Popconfirm
                v-if="
                  auth.can('bots.manage') &&
                  auth.moduleEnabled('clone') &&
                  record.clone_enabled
                "
                title="复制欢迎配置和按钮并创建一个停用机器人？"
                @confirm="cloneBot(record.id)"
              >
                <Button size="small" type="link">克隆</Button>
              </Popconfirm>
              <Popconfirm
                v-if="auth.can('bots.manage')"
                title="删除机器人会同时删除按钮配置和群发记录，确认继续？"
                @confirm="removeBot(record.id)"
              >
                <Button danger size="small" type="link">删除</Button>
              </Popconfirm>
            </Space>
          </template>
        </template>
      </Table>
    </Card>

    <details class="bot-runtime-note">
      <summary>机器人如何应用启停与令牌变更</summary>
      <p>
        启停按钮保存配置。{{
          auth.can('modules.manage') && auth.can('bots.manage')
            ? '请在模块管理开启机器人轮询与投递，并核对令牌。'
            : '请联系管理员核对机器人轮询与投递开关及令牌配置。'
        }}单机身份校验与首次拉取成功后才显示轮询中。停止后，在途请求可能先完成。
      </p>
    </details>

    <BotEditorModal
      v-if="auth.can('bots.operate')"
      ref="editorModal"
      :can-manage="auth.can('bots.manage')"
      :can-start="!failure"
      :on-saved="loadData"
    />
  </ManagementPage>
</template>

<style scoped>
.bot-directory-filters {
  margin-block-end: 1rem;
}

.bot-directory-filters .management-toolbar-actions {
  width: 100%;
}

.bot-directory :deep(.ant-btn .lucide) {
  display: inline-block;
  vertical-align: -0.14em;
}

.bot-identity {
  display: flex;
  gap: 0.7rem;
  align-items: center;
  min-width: 0;
}

.bot-identity-icon {
  display: grid;
  flex: 0 0 2.125rem;
  place-items: center;
  width: 2.125rem;
  height: 2.125rem;
  color: var(--bot-muted, var(--management-secondary));
  background: var(--bot-canvas, var(--management-canvas));
  border: 1px solid var(--bot-border, var(--management-divider));
  border-radius: 0.475rem;
}

.bot-identity-text {
  display: grid;
  gap: 0.12rem;
  min-width: 0;
}

.bot-identity-text > * {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.bot-identity-text > span,
.bot-id {
  font-size: 0.8125rem;
  font-variant-numeric: tabular-nums;
  color: var(--bot-muted, var(--management-secondary));
}

.bot-state {
  display: inline-flex;
  gap: 0.45em;
  align-items: center;
  color: var(--bot-muted, var(--management-secondary));
  white-space: nowrap;
}

.bot-state::before {
  width: 0.43em;
  height: 0.43em;
  content: '';
  background: currentcolor;
  border-radius: 50%;
}

.bot-state-on {
  font-weight: 650;
  color: var(--bot-accent, var(--management-focus));
}

.bot-runtime-note {
  margin-block-start: 1rem;
  font-size: 0.8125rem;
  line-height: 1.65;
  color: var(--bot-muted, var(--management-secondary));
  overflow-wrap: anywhere;
}

.bot-runtime-note > summary {
  width: fit-content;
  padding-block: 0.375rem;
  cursor: pointer;
}

.bot-runtime-note > p {
  margin: 0.2rem 0 0 1rem;
}
</style>
