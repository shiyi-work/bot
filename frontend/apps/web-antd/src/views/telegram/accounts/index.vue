<script lang="ts" setup>
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { TelegramLoginAccount } from '#/api/telegram-accounts';

import { onMounted, reactive, shallowRef, useTemplateRef } from 'vue';

import { ChevronRight, MonitorSmartphone, RotateCw, User } from '@vben/icons';

import {
  Alert,
  Button,
  Card,
  Input,
  message,
  Popconfirm,
  Space,
  Table,
} from 'ant-design-vue';
import dayjs from 'dayjs';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  checkTelegramLoginAccountApi,
  deleteTelegramLoginAccountApi,
  getTelegramLoginAccountsApi,
} from '#/api/telegram-accounts';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import { useLatestList } from '../use-latest-list';
import AccountLoginModal from './account-login-modal.vue';
import { useLoginStatus } from './use-login-status';

const auth = useAuthStore();
const loginModal = useTemplateRef('loginModal');
const checkingAccountIds = reactive(new Set<number>());
const keyword = shallowRef('');
const {
  busy: networkBusy,
  ready: loginReady,
  refresh: refreshNetwork,
  status: network,
} = useLoginStatus();
const {
  items: accounts,
  load: loadAccounts,
  loading,
  pagination,
} = useLatestList(
  (params) =>
    getTelegramLoginAccountsApi({ ...params, search: keyword.value.trim() }),
  {
    onError: (error) =>
      message.error(botApiErrorMessage(error, '加载 Telegram 账号失败')),
    retainOnError: true,
  },
);

const columns: TableColumnsType<TelegramLoginAccount> = [
  {
    title: '账号',
    dataIndex: 'label',
    key: 'label',
    fixed: 'left',
    width: 220,
  },
  { title: '会话状态', dataIndex: 'status', key: 'status', width: 146 },
  { title: '手机号', dataIndex: 'phone', key: 'phone', width: 150 },
  {
    title: 'Telegram ID',
    dataIndex: 'telegram_id',
    key: 'telegram_id',
    width: 148,
  },
  { title: '姓名', key: 'name', width: 146 },
  {
    title: '最近错误',
    dataIndex: 'last_error',
    key: 'last_error',
    ellipsis: true,
    width: 180,
  },
  {
    title: '最近检查',
    dataIndex: 'last_checked_at',
    key: 'last_checked_at',
    width: 164,
  },
  { title: '更新时间', dataIndex: 'updated_at', key: 'updated_at', width: 164 },
  { title: '操作', key: 'actions', fixed: 'right', width: 210 },
];

const statusTextMap: Record<string, string> = {
  code_sent: '等待验证码',
  error: '登录失败',
  logged_in: '已登录',
  password_required: '等待二级密码',
  pending: '处理中',
  session_expired: '会话失效',
};

function statusText(status: string) {
  return statusTextMap[status] || status || '-';
}

function statusColor(status: string) {
  if (status === 'logged_in') return 'success';
  if (['code_sent', 'password_required', 'pending'].includes(status)) {
    return 'warning';
  }
  return 'error';
}

function asTelegramAccount(record: unknown) {
  return record as TelegramLoginAccount;
}

function displayName(account: TelegramLoginAccount) {
  return (
    [account.first_name, account.last_name].filter(Boolean).join(' ') || '-'
  );
}

function formatDate(value: null | string) {
  return value ? dayjs(value).format('YYYY-MM-DD HH:mm:ss') : '-';
}

function reloginText(account: TelegramLoginAccount) {
  return ['code_sent', 'password_required'].includes(account.status)
    ? '继续登录'
    : '重新登录';
}

async function checkAccount(account: TelegramLoginAccount) {
  if (!loginReady.value || account.status !== 'logged_in') return;
  if (checkingAccountIds.has(account.id)) return;
  checkingAccountIds.add(account.id);
  try {
    const updated = await checkTelegramLoginAccountApi(account.id);
    accounts.value = accounts.value.map((item) =>
      item.id === updated.id ? updated : item,
    );
    message.success(
      updated.status === 'logged_in'
        ? '账号状态正常'
        : '账号状态已更新，请按提示重新登录',
    );
    await loadAccounts();
  } catch (error) {
    message.error(botApiErrorMessage(error, '账号状态检查失败'));
    if (
      error instanceof BotApiError &&
      [403, 503].includes(error.status ?? 0)
    ) {
      await refreshNetwork();
    }
  } finally {
    checkingAccountIds.delete(account.id);
  }
}

async function removeAccount(id: number) {
  try {
    await deleteTelegramLoginAccountApi(id);
    message.success('本地 Telegram 账号记录已删除');
    if (
      accounts.value.length === 1 &&
      accounts.value[0]?.id === id &&
      pagination.page > 1
    ) {
      pagination.page -= 1;
    }
    await loadAccounts();
  } catch (error) {
    message.error(botApiErrorMessage(error, '删除本地账号记录失败'));
  }
}

function search() {
  pagination.page = 1;
  loadAccounts();
}

function handleTableChange(next: TablePaginationConfig) {
  pagination.page = next.current || 1;
  pagination.pageSize = next.pageSize || 20;
  loadAccounts();
}

function showTotal(total: number) {
  return `共 ${total} 个账号`;
}

function refreshPage() {
  void loadAccounts();
  void refreshNetwork();
}

onMounted(loadAccounts);
</script>

<template>
  <ManagementPage
    description="登录 Telegram 用户账号，检查和维护本地会话。"
    title="Telegram 账号"
  >
    <Card class="account-directory">
      <template #title>
        <div class="management-toolbar">
          <h2 class="text-base font-semibold">账号列表</h2>
          <Button
            :disabled="!loginReady"
            type="primary"
            @click="loginModal?.openLogin()"
          >
            <template #icon>
              <MonitorSmartphone :size="15" aria-hidden="true" />
            </template>
            登录账号
          </Button>
        </div>
      </template>

      <section class="account-network">
        <div>
          <h3 class="font-semibold">账号登录与会话检查</h3>
          <p v-if="networkBusy">正在核对登录条件…</p>
          <p v-else-if="!network" role="alert">
            未能读取登录状态，请刷新重试。
          </p>
          <p v-else-if="!network.credentials_configured">
            API 凭据未就绪，请{{
              auth.can('settings.manage')
                ? '在运行设置核对 API 凭据'
                : '联系管理员核对 API 凭据'
            }}。
          </p>
          <p v-else-if="!network.ready">登录暂不可用，请核对账号模块和凭据。</p>
          <p v-else>已满足手动登录与会话检查条件，实际结果以每次请求为准。</p>
        </div>
      </section>
      <Alert
        class="account-setup-note mb-4"
        message="Telegram API ID 和 API Hash 在运行设置中配置。"
        show-icon
        :type="network && !network.credentials_configured ? 'warning' : 'info'"
      >
        <template #description>
          个人 Bark 私聊提醒需本人授权。采集 TRONSentinel
          消息前请先选择采集账号。
        </template>
        <template v-if="auth.can('settings.manage')" #action>
          <RouterLink class="account-settings-link" to="/admin/settings">
            打开运行设置 <ChevronRight :size="15" aria-hidden="true" />
          </RouterLink>
        </template>
      </Alert>

      <div class="management-toolbar account-directory-filters">
        <div class="management-toolbar-actions">
          <Input.Search
            v-model:value="keyword"
            allow-clear
            enter-button="搜索"
            placeholder="搜索标签、手机号、用户名或姓名"
            aria-label="搜索 Telegram 账号"
            class="management-search"
            @search="search"
          />
          <Button
            :loading="loading"
            :disabled="networkBusy"
            @click="refreshPage"
          >
            <template v-if="!loading" #icon>
              <RotateCw :size="14" aria-hidden="true" />
            </template>
            刷新
          </Button>
        </div>
      </div>

      <Table
        :columns="columns"
        :data-source="accounts"
        :loading="loading"
        :pagination="{
          current: pagination.page,
          pageSize: pagination.pageSize,
          showSizeChanger: true,
          showTotal,
          total: pagination.total,
        }"
        :scroll="{ x: 1528 }"
        row-key="id"
        sticky
        @change="handleTableChange"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'label'">
            <div class="account-identity">
              <span class="account-identity-icon">
                <User :size="16" aria-hidden="true" />
              </span>
              <span class="account-identity-text">
                <strong :title="record.label">{{
                  record.label || '未命名账号'
                }}</strong>
                <span v-if="record.username" :title="`@${record.username}`">
                  @{{ record.username }}
                </span>
              </span>
            </div>
          </template>
          <template v-else-if="column.key === 'telegram_id'">
            <span class="account-detail">{{ record.telegram_id ?? '—' }}</span>
          </template>
          <template v-else-if="column.key === 'name'">
            {{ displayName(asTelegramAccount(record)) }}
          </template>
          <template v-else-if="column.key === 'status'">
            <span class="account-state" :data-tone="statusColor(record.status)">
              {{ statusText(record.status) }}
            </span>
          </template>
          <template v-else-if="column.key === 'last_error'">
            <span :title="record.last_error">{{
              record.last_error || '-'
            }}</span>
          </template>
          <template v-else-if="column.key === 'last_checked_at'">
            <time
              v-if="record.last_checked_at"
              class="account-detail"
              :datetime="record.last_checked_at"
            >
              {{ formatDate(record.last_checked_at) }}
            </time>
            <span v-else class="account-detail">—</span>
          </template>
          <template v-else-if="column.key === 'updated_at'">
            <time class="account-detail" :datetime="record.updated_at">
              {{ formatDate(record.updated_at) }}
            </time>
          </template>
          <template v-else-if="column.key === 'actions'">
            <Space :size="0">
              <Button
                size="small"
                type="link"
                :disabled="!loginReady"
                @click="loginModal?.openLogin(asTelegramAccount(record))"
              >
                {{ reloginText(asTelegramAccount(record)) }}
              </Button>
              <Button
                v-if="record.status === 'logged_in'"
                :disabled="!loginReady"
                :loading="checkingAccountIds.has(record.id)"
                size="small"
                type="link"
                @click="checkAccount(asTelegramAccount(record))"
              >
                状态检查
              </Button>
              <Popconfirm
                cancel-text="取消"
                ok-text="只删除本地记录"
                title="仅删除本地保存的账号和会话，不会删除 Telegram 账号。确认继续？"
                @confirm="removeAccount(record.id)"
              >
                <Button danger size="small" type="link">删除</Button>
              </Popconfirm>
            </Space>
          </template>
        </template>
      </Table>
    </Card>

    <AccountLoginModal
      ref="loginModal"
      :ready="loginReady"
      :on-account-changed="loadAccounts"
      @runtime-unavailable="refreshNetwork"
    />
  </ManagementPage>
</template>

<style scoped>
.account-network {
  display: flex;
  gap: 1rem;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 1rem;
  margin-bottom: 1rem;
  border-bottom: 1px solid var(--bot-border, var(--management-divider));
}

.account-network p {
  margin: 0.25rem 0 0;
  font-size: 0.8125rem;
  color: var(--bot-muted, var(--management-secondary));
}

.account-directory-filters {
  margin-block-end: 1rem;
}

.account-directory-filters .management-toolbar-actions {
  width: 100%;
}

.account-directory :deep(.ant-btn .lucide) {
  display: inline-block;
  vertical-align: -0.14em;
}

.account-identity {
  display: flex;
  gap: 0.7rem;
  align-items: center;
  min-width: 0;
}

.account-identity-icon {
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

.account-identity-text {
  display: grid;
  gap: 0.12rem;
  min-width: 0;
}

.account-identity-text > * {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.account-identity-text > span,
.account-detail {
  font-size: 0.8125rem;
  font-variant-numeric: tabular-nums;
  color: var(--bot-muted, var(--management-secondary));
}

.account-state {
  display: inline-flex;
  gap: 0.45em;
  align-items: center;
  font-weight: 650;
  white-space: nowrap;
}

.account-state::before {
  width: 0.43em;
  height: 0.43em;
  content: '';
  background: currentcolor;
  border-radius: 50%;
}

.account-state[data-tone='success'] {
  color: var(--bot-accent, var(--management-focus));
}

.account-state[data-tone='warning'] {
  color: var(--bot-warn, light-dark(#7b4d0b, #eaca86));
}

.account-state[data-tone='error'] {
  color: var(--bot-danger, light-dark(#a32b39, #f1a1aa));
}

.account-setup-note {
  flex-wrap: wrap;
  row-gap: 0.5rem;
}

.account-settings-link {
  display: inline-flex;
  gap: 0.2rem;
  align-items: center;
  font-weight: 600;
  white-space: nowrap;
}
</style>
