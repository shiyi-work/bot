<script setup lang="ts">
import type { TableColumnsType } from 'ant-design-vue';

import type { BalanceOwner } from '#/api/commerce-balances';
import type { TelegramUser } from '#/api/telegram-directory';

import { computed, shallowRef, useTemplateRef, watch } from 'vue';
import { useRoute } from 'vue-router';

import { Alert, Button, Tag } from 'ant-design-vue';

import { getTelegramUsersApi } from '#/api/telegram-directory';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import DirectoryTable from '../directory-table.vue';
import BalanceEditor from './balance-editor.vue';
import BalanceHistory from './balance-history.vue';
import { isCommerceAmount } from './commerce-amount';

const auth = useAuthStore();
const route = useRoute();
const viewer = computed(() =>
  auth.moduleEnabled('commerce') &&
  auth.can('commerce.orders') &&
  auth.can('directory.read') &&
  auth.can('bots.read')
    ? auth.session?.user?.id
    : undefined,
);
const table = useTemplateRef<{ reload: () => void }>('table');
const dialog = shallowRef<{
  mode: 'edit' | 'history';
  owner: BalanceOwner;
  user: TelegramUser;
}>();
const columns: TableColumnsType<TelegramUser> = [
  {
    title: 'Telegram 用户 ID',
    dataIndex: 'telegram_id',
    key: 'telegram_id',
    fixed: 'left',
    width: 190,
  },
  { title: '用户名 / 姓名', key: 'user', width: 175 },
  { title: '机器人', dataIndex: 'bot_name', key: 'bot_name', width: 155 },
  {
    title: 'TRX 余额',
    key: 'trx_balance',
    align: 'right',
    width: 190,
  },
  {
    title: 'USDT 余额',
    key: 'usdt_balance',
    align: 'right',
    width: 190,
  },
  { title: '状态', key: 'status', width: 100 },
  { title: '操作', key: 'actions', fixed: 'right', width: 200 },
];

function canEdit(user: TelegramUser) {
  return (
    user.is_active &&
    !user.is_bot &&
    !!user.telegram_bot_id &&
    !!user.balance_version &&
    isCommerceAmount(user.trx_balance ?? '', true) &&
    isCommerceAmount(user.usdt_balance ?? '', true)
  );
}

function open(user: TelegramUser, mode: 'edit' | 'history') {
  if (
    !viewer.value ||
    !user.telegram_bot_id ||
    dialog.value ||
    (mode === 'edit' && !canEdit(user))
  )
    return;
  dialog.value = {
    mode,
    owner: {
      bot: user.bot,
      telegram_bot_id: user.telegram_bot_id,
      telegram_user_id: String(user.telegram_id),
      user: user.id,
    },
    user,
  };
}

function close() {
  dialog.value = undefined;
}

function reload() {
  close();
  table.value?.reload();
}

// 切换操作员、机器人或离开页面时，旧调账草稿和历史都不再有效。
watch([viewer, () => route.fullPath], close, { flush: 'sync' });
</script>

<template>
  <ManagementPage
    title="订单用户"
    :description="
      viewer
        ? '按机器人查看账面余额、冻结金额和可用余额。调整账面余额时不能动用冻结款，每次调整都会记录操作员与原因。'
        : undefined
    "
  >
    <DirectoryTable
      v-if="viewer"
      :key="viewer"
      ref="table"
      v-slot="{ busy, column, record }"
      :columns="columns"
      :query="getTelegramUsersApi"
      :width="1200"
      label="搜索订单用户"
      placeholder="搜索 ID、用户名或姓名"
      route-name="CommerceUsers"
      title="用户列表"
    >
      <template v-if="column.key === 'user'">
        <div class="break-all">
          {{ record.username ? `@${record.username}` : '—' }}
        </div>
        <div class="text-muted-foreground break-all text-xs">
          {{ [record.first_name, record.last_name].filter(Boolean).join(' ') }}
        </div>
      </template>
      <template
        v-else-if="
          column.key === 'trx_balance' || column.key === 'usdt_balance'
        "
      >
        <div v-if="record[column.key] != null" class="break-all tabular-nums">
          <div>账面 {{ record[column.key] }}</div>
          <div class="text-muted-foreground text-xs">
            冻结
            {{
              (column.key === 'trx_balance'
                ? record.trx_frozen
                : record.usdt_frozen) ?? '—'
            }}
          </div>
          <div class="font-medium">
            可用
            {{
              (column.key === 'trx_balance'
                ? record.trx_available
                : record.usdt_available) ?? '—'
            }}
          </div>
        </div>
        <span v-else>—</span>
      </template>
      <template v-else-if="column.key === 'status'">
        <Tag v-if="record.is_bot" color="blue">Bot</Tag>
        <Tag v-else-if="!record.is_active">停用</Tag>
        <Tag v-else-if="!record.telegram_bot_id">未绑定</Tag>
        <Tag v-else-if="!record.balance_version">只读</Tag>
        <Tag v-else color="success">活跃</Tag>
      </template>
      <template v-else-if="column.key === 'actions'">
        <Button
          size="small"
          type="link"
          :disabled="busy || !canEdit(record as TelegramUser)"
          @click="open(record as TelegramUser, 'edit')"
        >
          编辑余额
        </Button>
        <Button
          size="small"
          type="link"
          :disabled="busy || !record.telegram_bot_id"
          @click="open(record as TelegramUser, 'history')"
        >
          调账记录
        </Button>
      </template>
    </DirectoryTable>
    <Alert
      v-else
      type="warning"
      show-icon
      message="当前账号无权查看订单用户。"
    />
    <BalanceEditor
      v-if="dialog?.mode === 'edit'"
      :owner="dialog.owner"
      :user="dialog.user"
      @close="close"
      @reload="reload"
    />
    <BalanceHistory
      v-if="dialog?.mode === 'history'"
      :owner="dialog.owner"
      :user="dialog.user"
      @close="close"
    />
  </ManagementPage>
</template>
