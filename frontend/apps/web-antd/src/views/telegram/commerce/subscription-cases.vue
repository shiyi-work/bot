<script lang="ts" setup>
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type {
  CaseStatus,
  SubscriptionCase,
} from '#/api/commerce-subscription-cases';

import { shallowRef, watch } from 'vue';

import { Alert, Button, Card, Input, Select, Table, Tag } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { COMMERCE_PAGE_SIZE } from '#/api/commerce';
import { getSubscriptionCasesApi } from '#/api/commerce-subscription-cases';

import ListSearchToolbar from '../components/list-search-toolbar.vue';
import ManagementPage from '../components/management-page.vue';
import { useLatestList } from '../use-latest-list';
import { formatCommerceTime } from './commerce-display';
import SubscriptionCaseDetail from './subscription-case-detail.vue';
import { useSubscriptionOperator } from './use-subscription-operator';

const operator = useSubscriptionOperator('cases');
const keyword = shallowRef('');
const botNumber = shallowRef('');
const status = shallowRef<'all' | CaseStatus>('manual');
const filters = shallowRef<{ bot?: number; search?: string }>({});
const target = shallowRef<SubscriptionCase>();
const validation = shallowRef('');
const states = {
  manual: '待人工处理',
  released: '已解冻',
  settled: '已结算',
};
const columns: TableColumnsType<SubscriptionCase> = [
  { key: 'source', title: '机器人与套餐', width: 224 },
  { key: 'order', title: '订单号', width: 230 },
  { key: 'amount', title: '原冻结金额', width: 160 },
  { key: 'state', title: '进度', width: 138 },
  { key: 'time', title: '转人工时间（北京时间）', width: 196 },
  { key: 'action', title: '操作', fixed: 'right', width: 112 },
];
const { clear, failure, items, loading, load, pagination } =
  useLatestList<SubscriptionCase>(
    async (page, signal) => {
      const query = { ...page, ...filters.value, status: status.value };
      const result = await getSubscriptionCasesApi(query, signal);
      if (
        result.results.some(
          (entry) =>
            (query.bot && entry.bot !== query.bot) ||
            !Object.hasOwn(states, entry.status) ||
            (query.status !== 'all' && entry.status !== query.status),
        )
      )
        throw new BotApiError(undefined, '返回的待办与查询条件不符，请刷新。');
      return result;
    },
    {
      isInvalidPage: (error) =>
        error instanceof BotApiError && error.status === 404,
    },
  );
pagination.pageSize = COMMERCE_PAGE_SIZE;

function reload() {
  if (operator.value) void load();
}

function apply() {
  target.value = undefined;
  clear();
  pagination.page = 1;
  const id = botNumber.value.trim();
  if (id && (!/^[1-9]\d*$/u.test(id) || !Number.isSafeInteger(Number(id)))) {
    validation.value = '请输入有效的机器人编号。';
    return;
  }
  validation.value = '';
  filters.value = {
    bot: id ? Number(id) : undefined,
    search: keyword.value.trim() || undefined,
  };
  reload();
}

function reset() {
  keyword.value = '';
  botNumber.value = '';
  status.value = 'manual';
  apply();
}

function changePage(next: TablePaginationConfig) {
  pagination.page = next.current ?? 1;
  pagination.pageSize = next.pageSize ?? pagination.pageSize;
  reload();
}

function inspect(id: string) {
  if (operator.value && !loading.value)
    target.value = items.value.find((entry) => entry.operation_id === id);
}

watch(operator, reset, { immediate: true, flush: 'sync' });
</script>

<template>
  <ManagementPage
    title="订阅异常待办"
    description="仅显示已转人工的外部订阅订单。核实期间保留原冻结款和预留库存，不自动扣款或解冻。"
  >
    <Alert
      v-if="!operator"
      message="当前账号无权处理订阅异常，或订阅模块已关闭。"
      show-icon
      type="warning"
    />
    <Card v-else :key="operator">
      <template #title>
        <div class="management-toolbar">
          <div class="management-toolbar-actions">
            <Select
              v-model:value="status"
              aria-label="待办状态"
              class="w-36"
              :options="[
                { value: 'manual', label: states.manual },
                { value: 'settled', label: states.settled },
                { value: 'released', label: states.released },
                { value: 'all', label: '全部人工订单' },
              ]"
              @change="apply"
            />
            <Input
              v-model:value="botNumber"
              allow-clear
              aria-label="机器人编号"
              class="w-36"
              inputmode="numeric"
              placeholder="全部机器人"
              @press-enter="apply"
            />
          </div>
          <ListSearchToolbar
            v-model="keyword"
            label="搜索异常订单"
            placeholder="商品名或完整订单号"
            @refresh="validation ? apply() : reload()"
            @reset="reset"
            @search="apply"
          />
        </div>
      </template>
      <Alert v-if="validation" :message="validation" show-icon type="warning" />
      <Alert
        v-else-if="failure"
        :message="
          botApiErrorMessage(failure.cause, '无法读取待办，请刷新重试。')
        "
        show-icon
        type="error"
      />
      <Table
        v-else
        :columns="columns"
        :data-source="items"
        :loading="loading"
        row-key="operation_id"
        :locale="{ emptyText: '暂无符合条件的人工订单' }"
        :scroll="{ x: 1060 }"
        :pagination="{
          current: pagination.page,
          pageSize: pagination.pageSize,
          total: pagination.total,
          showSizeChanger: true,
          showTotal: (total: number) => `共 ${total} 笔`,
        }"
        @change="changePage"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'source'">
            <div class="break-all font-medium">
              {{ record.bot_name }} · #{{ record.bot }}
            </div>
            <span class="break-all text-xs text-muted-foreground"
              >{{ record.service_name }} · {{ record.product_name }} ×
              {{ record.quantity }}</span
            >
          </template>
          <span v-else-if="column.key === 'order'" class="break-all">{{
            record.operation_id
          }}</span>
          <span v-else-if="column.key === 'amount'" class="tabular-nums"
            >{{ record.amount }} {{ record.currency }}</span
          >
          <template v-else-if="column.key === 'state'">
            <Tag :color="record.status === 'manual' ? 'warning' : 'default'">{{
              states[record.status as CaseStatus]
            }}</Tag>
            <div v-if="record.late_result" class="mt-1 text-xs">有迟到回执</div>
          </template>
          <template v-else-if="column.key === 'time'">
            {{
              record.manual_at
                ? formatCommerceTime(record.manual_at, 'YYYY-MM-DD HH:mm:ss')
                : '—'
            }}
          </template>
          <Button
            v-else-if="column.key === 'action'"
            :disabled="loading"
            size="small"
            @click="inspect(record.operation_id)"
          >
            {{ record.status === 'manual' ? '核实处理' : '查看记录' }}
          </Button>
        </template>
      </Table>
      <SubscriptionCaseDetail
        v-if="target"
        :key="target.operation_id"
        :target="target"
        @close="target = undefined"
        @updated="reload"
      />
    </Card>
  </ManagementPage>
</template>
