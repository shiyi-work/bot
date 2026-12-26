<script lang="ts" setup>
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { EntityOption } from '../use-entity-options';

import type { CommerceCurrency, CommerceDates } from '#/api/commerce';
import type { CommerceOrder, OrderStatus } from '#/api/commerce-orders';

import { computed, onActivated, onDeactivated, shallowRef, watch } from 'vue';

import { Alert, Button, Card, Select, Table, Tag } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { COMMERCE_PAGE_SIZE } from '#/api/commerce';
import { getCommerceOrdersApi } from '#/api/commerce-orders';
import { getRechargeBotsApi } from '#/api/commerce-recharges';
import { useAuthStore } from '#/store';

import ListSearchToolbar from '../components/list-search-toolbar.vue';
import ManagementPage from '../components/management-page.vue';
import EntitySelect from '../entity-select.vue';
import { useEntityOptions } from '../use-entity-options';
import { useLatestList } from '../use-latest-list';
import CommerceDateFilter from './commerce-date-filter.vue';
import {
  formatCommerceTime,
  handlingLabel,
  orderStatus,
  orderStatuses,
  paymentLabel,
} from './commerce-display';
import CommerceSummary from './commerce-summary.vue';
import OrderDetail from './order-detail.vue';

const auth = useAuthStore();
const canDeliver = computed(() => auth.can('commerce.orders'));
const canRead = computed(
  () => auth.can('commerce.orders.read') || canDeliver.value,
);
const keyword = shallowRef('');
const appliedKeyword = shallowRef('');
const status = shallowRef<OrderStatus>();
const currency = shallowRef<CommerceCurrency>();
const dates = shallowRef<CommerceDates>({});
const target = shallowRef<CommerceOrder>();
const {
  hasMore,
  listLoading,
  loadMore,
  options,
  reset: resetBots,
  search: searchBots,
  select,
  selected,
} = useEntityOptions({
  label: (bot) => `${bot.name} · #${bot.id}`,
  list: getRechargeBotsApi,
});

const {
  clear,
  failure,
  items,
  load: loadOrders,
  loading,
  pagination,
  summary,
} = useLatestList(
  async (params, signal) => {
    const bot = selected.value?.value;
    const query = {
      ...params,
      ...dates.value,
      bot,
      currency: currency.value,
      search: appliedKeyword.value || undefined,
      status: status.value,
    };
    const result = await getCommerceOrdersApi(query, signal);
    if (bot && result.results.some((row) => row.bot !== bot)) {
      throw new Error('订单与所选机器人不一致');
    }
    if (
      !result.summary &&
      (query.currency || query.created_from || query.created_to)
    ) {
      throw new BotApiError(
        undefined,
        '当前服务不支持币种和日期筛选，请重置后查询。',
      );
    }
    return result;
  },
  {
    isInvalidPage: (error) =>
      error instanceof BotApiError && error.status === 404,
  },
);
pagination.pageSize = COMMERCE_PAGE_SIZE;
const columns: TableColumnsType<CommerceOrder> = [
  { key: 'product', title: '商品与订单号' },
  { key: 'bot', title: '机器人', width: 152 },
  { dataIndex: 'telegram_user_id', title: '用户 ID', width: 184 },
  { align: 'right', key: 'total', title: '订单金额', width: 155 },
  { key: 'status', title: '交易状态', width: 126 },
  { key: 'handling_status', title: '人工处理', width: 104 },
  { key: 'created_at', title: '下单时间', width: 124 },
  { fixed: 'right', key: 'action', title: '操作', width: 82 },
];

function load() {
  if (canRead.value) return loadOrders();
}

function search() {
  clear();
  appliedKeyword.value = keyword.value.trim();
  pagination.page = 1;
  return load();
}

function selectBot(option?: EntityOption) {
  select(option);
  return search();
}

function reset() {
  keyword.value = '';
  status.value = undefined;
  currency.value = undefined;
  dates.value = {};
  resetBots();
  return search();
}

function changePage(next: TablePaginationConfig) {
  pagination.page = next.current ?? 1;
  pagination.pageSize = next.pageSize ?? pagination.pageSize;
  return load();
}

function showDetail(id: string) {
  target.value = items.value.find((item) => item.public_id === id);
}

watch(
  [() => auth.session?.user?.id, canRead],
  () => {
    // 清空上一会话的订单、筛选和下拉选项，同时让旧请求失效。
    target.value = undefined;
    return reset();
  },
  { immediate: true },
);
onActivated(() => {
  if (!loading.value) load();
});
onDeactivated(() => {
  target.value = undefined;
});
</script>

<template>
  <ManagementPage title="商城订单">
    <template v-if="canRead" #description>
      <p v-if="canDeliver">
        核对商品、下单用户和支付方式。实际交付完成后，在订单详情中标记已交付。
      </p>
      <p v-else-if="auth.can('commerce.orders.handle')">
        可在详情中标记人工处理进度。交付状态仅供查看。
      </p>
      <p v-else>当前为只读模式，可查看商品、订单金额、支付方式和交付状态。</p>
    </template>
    <Alert
      v-if="!canRead"
      show-icon
      type="warning"
      message="当前账号无权查看商城订单。"
    />
    <Card v-else :key="auth.session?.user?.id">
      <template #title>
        <div class="management-toolbar">
          <div class="management-toolbar-actions">
            <EntitySelect
              v-if="auth.can('commerce.recharges')"
              allow-clear
              class="w-48"
              :has-more="hasMore"
              :loading="listLoading"
              :options="options"
              placeholder="筛选机器人"
              :value="selected?.value"
              @load-more="loadMore"
              @search="searchBots"
              @select="selectBot"
            />
            <Select
              v-model:value="currency"
              allow-clear
              aria-label="订单币种"
              class="w-28"
              :options="[{ value: 'TRX' }, { value: 'USDT' }]"
              placeholder="全部币种"
              @change="search"
            />
            <Select
              v-model:value="status"
              allow-clear
              aria-label="订单状态"
              class="w-32"
              :options="orderStatuses"
              placeholder="全部状态"
              @change="search"
            />
          </div>
          <ListSearchToolbar
            v-model="keyword"
            label="搜索订单"
            placeholder="订单号、用户 ID 或商品名称"
            @refresh="load"
            @reset="reset"
            @search="search"
          />
        </div>
        <CommerceDateFilter v-model="dates" class="mt-3" @change="search" />
      </template>
      <CommerceSummary
        v-if="summary"
        amount-label="已成交订单金额（含商品码）"
        :statuses="orderStatuses"
        :summary="summary"
        :total="pagination.total"
      />
      <Alert
        v-if="failure"
        :message="
          botApiErrorMessage(failure.cause, '订单加载失败，请刷新重试。')
        "
        show-icon
        type="error"
      >
        <template #action>
          <Button size="small" :loading="loading" @click="load">重试</Button>
        </template>
      </Alert>
      <Table
        v-else
        :columns="columns"
        :data-source="items"
        :loading="loading"
        :locale="{
          emptyText:
            selected ||
            status ||
            currency ||
            appliedKeyword ||
            dates.created_from ||
            dates.created_to
              ? '未找到符合条件的订单'
              : '暂无订单',
        }"
        :pagination="{
          current: pagination.page,
          pageSize: pagination.pageSize,
          showSizeChanger: true,
          showTotal: (total: number) => `共 ${total} 笔`,
          total: pagination.total,
        }"
        row-key="public_id"
        :scroll="{ x: 1124 }"
        @change="changePage"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'product'">
            <div class="break-all font-medium">
              <Tag v-if="record.subscription_days" color="processing">
                {{ record.subscription_days }} 天
              </Tag>
              {{ record.product_name }} × {{ record.quantity }}
            </div>
            <div class="text-muted-foreground font-mono text-xs">
              {{ record.public_id }}
            </div>
          </template>
          <template v-else-if="column.key === 'bot'">
            <div class="break-all">{{ record.bot_name }}</div>
            <div class="text-muted-foreground break-all text-xs">
              {{ record.telegram_bot_id }}
            </div>
          </template>
          <template v-else-if="column.key === 'total'">
            <span class="break-all tabular-nums">{{ record.total }}</span>
            {{ record.currency }}
            <div class="text-muted-foreground text-xs">
              {{ paymentLabel(record as CommerceOrder) }}
            </div>
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag :color="orderStatus(record.status).color">
              {{ orderStatus(record.status).label }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'handling_status'">
            {{ handlingLabel(record.handling_status) }}
          </template>
          <template v-else-if="column.key === 'created_at'">
            {{ formatCommerceTime(record.created_at, 'YYYY-MM-DD') }}
            <div class="text-muted-foreground text-xs tabular-nums">
              {{ formatCommerceTime(record.created_at, 'HH:mm:ss') }}
            </div>
          </template>
          <template v-else-if="column.key === 'action'">
            <Button
              size="small"
              type="link"
              :disabled="loading"
              @click="showDetail(record.public_id)"
            >
              详情
            </Button>
          </template>
        </template>
      </Table>
    </Card>
    <OrderDetail
      v-if="canRead && target"
      :key="target.public_id"
      :target="target"
      @close="target = undefined"
      @updated="load"
    />
  </ManagementPage>
</template>
