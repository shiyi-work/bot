<script lang="ts" setup>
import type {
  CenterOrder,
  CenterQuery,
  CenterSummary,
} from '#/api/commerce-center';

import { onActivated, onDeactivated, shallowRef, watch } from 'vue';

import { ChevronRight } from '@vben/icons';

import { Alert, Button, Empty, Pagination, Spin, Tag } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { COMMERCE_PAGE_SIZE } from '#/api/commerce';
import { getLocalOrderCenter, getOrderCenterApi } from '#/api/commerce-center';
import { useAuthStore } from '#/store';

import { useLatestList } from '../use-latest-list';
import {
  formatCommerceTime,
  handlingLabel,
  orderStatus,
  paymentLabel,
} from './commerce-display';
import OrderDetail from './order-detail.vue';
import RechargeDetail from './recharge-detail.vue';

const props = defineProps<{
  canRecharge: boolean;
  canShop: boolean;
  query: CenterQuery;
  refresh: number;
}>();
const auth = useAuthStore();
const target = shallowRef<CenterOrder>();
let centerAvailable = false;
const { clear, failure, items, load, loading, pagination, summary } =
  useLatestList<CenterOrder, CenterSummary>(
    async (page, signal) => {
      const params = { ...props.query, ...page };
      const allowed = { shop: props.canShop, recharge: props.canRecharge };
      let response;
      try {
        response = await getOrderCenterApi(params, signal);
        centerAvailable = true;
      } catch (error) {
        if (
          !centerAvailable &&
          auth.session?.local_access &&
          error instanceof BotApiError &&
          error.status === 404
        ) {
          response = await getLocalOrderCenter(params, allowed, signal);
        } else {
          throw error;
        }
      }
      if (
        response.results.some(
          (row) => !allowed[row.kind] || (params.bot && row.bot !== params.bot),
        ) ||
        (!allowed.shop && response.summary.shop) ||
        (!allowed.recharge && response.summary.recharge)
      ) {
        throw new BotApiError(undefined, '订单范围已变更，请刷新后重试。');
      }
      return response;
    },
    {
      isInvalidPage: (error) =>
        error instanceof BotApiError && error.status === 404,
    },
  );
pagination.pageSize = COMMERCE_PAGE_SIZE;

function changePage(page: number) {
  pagination.page = page;
  return load();
}

function orderId(row: CenterOrder) {
  return row.kind === 'shop' ? row.public_id : row.order_number;
}

function amount(row: CenterOrder) {
  if (row.kind === 'shop') return `${row.total} ${row.currency}`;
  if (row.amount) return `${row.amount} ${row.currency}`;
  return row.expected_amount
    ? `应到账 ${row.expected_amount} ${row.currency}`
    : '—';
}

watch(
  () => props.query,
  () => {
    target.value = undefined;
    clear();
    void changePage(1);
  },
  { immediate: true },
);
watch(() => props.refresh, load);
let inactive = false;
onDeactivated(() => {
  inactive = true;
  target.value = undefined;
  clear();
});
onActivated(() => {
  if (inactive) void load();
  inactive = false;
});
</script>

<template>
  <section class="results" aria-label="全部订单" :aria-busy="loading">
    <Alert
      v-if="failure"
      :message="botApiErrorMessage(failure.cause, '订单加载失败，请重试。')"
      show-icon
      type="error"
    >
      <template #action>
        <Button size="small" :loading="loading" @click="load"> 重试 </Button>
      </template>
    </Alert>
    <Spin v-else-if="loading && items.length === 0" class="block py-12" />
    <template v-else>
      <header class="totals">
        <div class="count">
          <strong>共 {{ pagination.total }} 笔</strong>
          <span>
            交易待处理
            {{
              (summary?.shop?.status_counts.paid ?? 0) +
              (summary?.shop?.status_counts.pending ?? 0) +
              (summary?.recharge?.status_counts.pending ?? 0)
            }}
          </span>
        </div>
        <div v-if="summary?.shop">
          <span>已成交商城订单金额（含商品码）</span>
          <strong>{{ summary.shop.amounts.USDT }} USDT</strong>
          <strong>{{ summary.shop.amounts.TRX }} TRX</strong>
        </div>
        <div v-if="summary?.recharge">
          <span>充值入账</span>
          <strong>{{ summary.recharge.amounts.USDT }} USDT</strong>
          <strong>{{ summary.recharge.amounts.TRX }} TRX</strong>
        </div>
      </header>
      <Empty
        v-if="items.length === 0"
        :image="Empty.PRESENTED_IMAGE_SIMPLE"
        description="未找到符合条件的订单"
      />
      <ul v-else class="m-0 list-none p-0">
        <li v-for="row in items" :key="row.kind + orderId(row)">
          <button
            class="order-row"
            :disabled="loading"
            type="button"
            @click="target = row"
          >
            <span class="kind">
              <Tag :color="row.kind === 'shop' ? 'blue' : 'purple'">{{
                row.kind === 'shop' ? '商城订单' : '充值订单'
              }}</Tag>
            </span>
            <span class="info">
              <span class="font-medium">
                <template v-if="row.kind === 'shop'">
                  {{ row.product_name }} × {{ row.quantity }}
                </template>
                <template v-else>{{
                  row.is_automatic ? '自动充值' : '历史申请'
                }}</template>
              </span>
              <span class="meta font-mono">{{ orderId(row) }}</span>
            </span>
            <span class="owner">
              <span>{{ row.bot_name }} · #{{ row.bot }}</span>
              <span class="meta">用户 {{ row.telegram_user_id }}</span>
            </span>
            <span class="value">
              <strong>{{ amount(row) }}</strong>
              <span v-if="row.kind === 'shop'" class="meta">
                {{ paymentLabel(row) }}
              </span>
              <time class="meta" :datetime="row.created_at">{{
                formatCommerceTime(row.created_at, 'YYYY-MM-DD HH:mm:ss')
              }}</time>
            </span>
            <span class="status grid justify-items-end gap-1">
              <Tag
                :color="
                  row.kind === 'shop'
                    ? orderStatus(row.status).color
                    : row.status === 'pending'
                      ? 'processing'
                      : row.status === 'credited'
                        ? 'success'
                        : 'default'
                "
              >
                {{
                  row.kind === 'recharge'
                    ? row.display_status
                    : orderStatus(row.status).label
                }}
              </Tag>
              <span v-if="row.handling_status" class="meta whitespace-nowrap">
                人工 · {{ handlingLabel(row.handling_status) }}
              </span>
            </span>
            <ChevronRight
              class="arrow size-4 text-muted-foreground"
              aria-hidden="true"
            />
          </button>
        </li>
      </ul>
      <Pagination
        v-if="pagination.total > pagination.pageSize"
        class="flex flex-wrap justify-end gap-y-2 pt-4"
        :current="pagination.page"
        :disabled="loading"
        :page-size="pagination.pageSize"
        :show-size-changer="false"
        :total="pagination.total"
        size="small"
        @change="changePage"
      />
    </template>
    <OrderDetail
      v-if="target?.kind === 'shop'"
      :key="target.public_id"
      :target="target"
      @close="target = undefined"
      @updated="load"
    />
    <RechargeDetail
      v-else-if="target?.kind === 'recharge'"
      :key="target.order_number"
      :target="target"
      @close="target = undefined"
      @updated="load"
    />
  </section>
</template>

<style scoped>
.results {
  min-width: 0;
  margin-top: 1.25rem;
  container-type: inline-size;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.totals,
.totals > div {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1rem;
  align-items: baseline;
}

.totals {
  justify-content: space-between;
  padding: 0.875rem 1rem;
  margin-bottom: 0.375rem;
  font-size: 0.8125rem;
  background: var(--bot-canvas);
  border-radius: 0.625rem;
}

.totals span,
.meta {
  color: var(--bot-muted);
}

.totals strong {
  font-size: 0.875rem;
}

.order-row {
  display: grid;
  grid-template-columns:
    auto minmax(0, 1.6fr) minmax(0, 1fr) minmax(10rem, 1fr)
    auto auto;
  gap: 0.5rem 1.25rem;
  align-items: center;
  width: 100%;
  padding: 1rem 0.75rem;
  text-align: left;
  border-bottom: 1px solid var(--bot-border);
}

.order-row :deep(.ant-tag) {
  margin: 0;
}

.order-row:hover,
.order-row:focus-visible {
  background: var(--bot-accent-surface);
}

.info,
.owner,
.value {
  display: grid;
  gap: 0.25rem;
}

.value {
  text-align: right;
}
.meta {
  font-size: 0.75rem;
}

@container (width < 54rem) {
  .totals {
    flex-direction: column;
  }
  .order-row {
    grid-template-areas: 'kind status' 'info value' 'owner owner';
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 0.5rem;
    padding: 1rem 0;
  }
  .kind {
    grid-area: kind;
  }
  .status {
    grid-area: status;
    text-align: right;
  }
  .info {
    grid-area: info;
  }
  .value {
    grid-area: value;
  }
  .owner {
    grid-area: owner;
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    gap: 0.25rem 0.75rem;
    font-size: 0.75rem;
    color: var(--bot-muted);
  }
  .arrow {
    display: none;
  }
}

@container (width < 32rem) {
  .order-row {
    grid-template-areas: 'kind status' 'info info' 'value value' 'owner owner';
  }
  .value {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    text-align: left;
  }
  .totals > div {
    column-gap: 0.5rem;
  }
}
</style>
