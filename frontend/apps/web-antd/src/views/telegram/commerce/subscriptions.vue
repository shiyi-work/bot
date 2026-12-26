<script lang="ts" setup>
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { EntityOption } from '../use-entity-options';

import type {
  ShopSubscription,
  SubscriptionStatus,
} from '#/api/commerce-subscriptions';

import { computed, onActivated, onDeactivated, shallowRef, watch } from 'vue';

import { Alert, Button, Card, Select, Table, Tag } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { COMMERCE_PAGE_SIZE } from '#/api/commerce';
import { getShopSubscriptionsApi } from '#/api/commerce-subscriptions';
import { useAuthStore } from '#/store';

import ListSearchToolbar from '../components/list-search-toolbar.vue';
import ManagementPage from '../components/management-page.vue';
import { useLatestList } from '../use-latest-list';
import { formatCommerceTime } from './commerce-display';
import OrderDetail from './order-detail.vue';
import ProductBotSelect from './product-bot-select.vue';

const auth = useAuthStore();
const allowed = computed(() => auth.can('commerce.subscriptions.read'));
const canViewOrders = computed(
  () => auth.moduleEnabled('orders') && auth.can('commerce.orders.read'),
);
const selected = shallowRef<EntityOption>();
const keyword = shallowRef('');
const status = shallowRef<SubscriptionStatus>();
const applied = shallowRef('');
const target = shallowRef<ShopSubscription>();
const columns: TableColumnsType<ShopSubscription> = [
  { key: 'product', title: '服务与最近购买', width: 196 },
  { key: 'owner', title: '机器人与用户', width: 204 },
  { key: 'status', title: '状态', width: 92 },
  { key: 'period', title: '有效期（北京时间）', width: 218 },
  { key: 'terms', title: '分段权益（北京时间）', width: 245 },
  { key: 'order', title: '最近订单', width: 230 },
  { key: 'action', title: '操作', width: 110, fixed: 'right' },
];
const { clear, failure, items, load, loading, pagination } =
  useLatestList<ShopSubscription>(
    async (page, signal) => {
      const bot = selected.value?.value;
      const result = await getShopSubscriptionsApi(
        {
          ...page,
          bot,
          search: applied.value || undefined,
          status: status.value,
        },
        signal,
      );
      if (bot && result.results.some((row) => row.bot !== bot)) {
        throw new BotApiError(
          undefined,
          '订阅与所选机器人不一致，请刷新重试。',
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

function refresh() {
  if (allowed.value) return load();
}
function search() {
  applied.value = keyword.value.trim();
  target.value = undefined;
  clear();
  pagination.page = 1;
  return refresh();
}
function reset() {
  selected.value = undefined;
  status.value = undefined;
  keyword.value = '';
  return search();
}
function changePage(next: TablePaginationConfig) {
  pagination.page = next.current ?? 1;
  pagination.pageSize = next.pageSize ?? pagination.pageSize;
  void refresh();
}
function showOrder(id: number) {
  target.value = items.value.find((row) => row.id === id);
}
watch([() => auth.session?.user?.id, allowed], reset, { immediate: true });
watch(canViewOrders, () => {
  target.value = undefined;
});
onDeactivated(() => {
  target.value = undefined;
  clear();
});
onActivated(() => {
  if (!loading.value) void refresh();
});
</script>

<template>
  <ManagementPage title="商品订阅">
    <template #description>
      <p>续订自原有效期结束时生效。分段权益按下单时的套餐和额度显示。</p>
    </template>
    <Alert
      v-if="!allowed"
      type="warning"
      message="当前账号无权查看商品订阅。"
      show-icon
    />
    <Card v-else :key="auth.session?.user?.id ?? 'local'">
      <template #title>
        <div class="management-toolbar">
          <div class="management-toolbar-actions">
            <ProductBotSelect
              v-if="auth.can('commerce.recharges')"
              :model-value="selected"
              filter
              class="w-52 max-w-full"
              @update:model-value="
                (option) => {
                  selected = option;
                  search();
                }
              "
            />
            <Select
              v-model:value="status"
              allow-clear
              aria-label="订阅状态"
              class="w-32"
              :options="[
                { label: '生效中', value: 'active' },
                { label: '已到期', value: 'expired' },
              ]"
              placeholder="全部状态"
              @change="search"
            />
          </div>
          <ListSearchToolbar
            v-model="keyword"
            label="搜索订阅"
            placeholder="商品、用户 ID 或最近订单号"
            @refresh="refresh"
            @reset="reset"
            @search="search"
          />
        </div>
      </template>
      <Alert
        v-if="failure"
        :message="
          botApiErrorMessage(failure.cause, '订阅列表加载失败，请重试。')
        "
        type="error"
        show-icon
      >
        <template #action>
          <Button size="small" :loading="loading" @click="refresh">重试</Button>
        </template>
      </Alert>
      <Table
        v-else
        :columns="columns"
        :data-source="items"
        :loading="loading"
        row-key="id"
        :scroll="{ x: 1295 }"
        :locale="{
          emptyText:
            selected || applied || status
              ? '没有符合条件的订阅'
              : '暂无订阅。用户购买套餐后，订阅会在这里显示。',
        }"
        :pagination="{
          current: pagination.page,
          pageSize: pagination.pageSize,
          total: pagination.total,
          showSizeChanger: true,
          showTotal: (total: number) => `共 ${total} 条`,
        }"
        @change="changePage"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'product'">
            <div
              v-if="record.service_name"
              class="break-all text-muted-foreground text-xs"
            >
              {{ record.service_name }} · #{{ record.service }}
            </div>
            <div class="break-all font-medium">{{ record.product_name }}</div>
            <span class="text-xs text-muted-foreground">
              最近购买 {{ record.subscription_days }} 天 ×
              {{ record.latest_quantity }} 份
              <template v-if="record.reminder_limit">
                · {{ record.reminder_limit }} 条</template
              >
            </span>
          </template>
          <template v-else-if="column.key === 'owner'">
            <div class="break-all">
              {{ record.bot_name }} · #{{ record.bot }}
            </div>
            <div class="text-xs text-muted-foreground">
              用户 {{ record.telegram_user_id }}
            </div>
          </template>
          <template v-else-if="column.key === 'status'">
            <Tag v-if="record.status === 'active'" color="success">生效中</Tag>
            <Tag v-else>已到期</Tag>
          </template>
          <template v-else-if="column.key === 'period'">
            <div class="tabular-nums">
              至
              {{ formatCommerceTime(record.expires_at, 'YYYY-MM-DD HH:mm:ss') }}
            </div>
            <div class="text-xs text-muted-foreground tabular-nums">
              自
              {{ formatCommerceTime(record.starts_at, 'YYYY-MM-DD HH:mm:ss') }}
            </div>
          </template>
          <template v-else-if="column.key === 'terms'">
            <div v-if="record.current_product_name" class="term">
              <div>
                当前 · {{ record.current_product_name
                }}<strong v-if="record.current_reminder_limit">
                  · {{ record.current_reminder_limit }} 条</strong
                >
              </div>
              <div
                v-if="record.current_starts_at && record.current_expires_at"
                class="tabular-nums text-muted-foreground text-xs"
              >
                自
                {{
                  formatCommerceTime(
                    record.current_starts_at,
                    'YYYY-MM-DD HH:mm:ss',
                  )
                }}<br />
                至
                {{
                  formatCommerceTime(
                    record.current_expires_at,
                    'YYYY-MM-DD HH:mm:ss',
                  )
                }}
              </div>
            </div>
            <div v-if="record.next_product_name" class="term">
              <div>
                下一档 · {{ record.next_product_name
                }}<strong v-if="record.next_reminder_limit">
                  · {{ record.next_reminder_limit }} 条</strong
                >
              </div>
              <div
                v-if="record.next_starts_at && record.next_expires_at"
                class="tabular-nums text-muted-foreground text-xs"
              >
                自
                {{
                  formatCommerceTime(
                    record.next_starts_at,
                    'YYYY-MM-DD HH:mm:ss',
                  )
                }}<br />
                至
                {{
                  formatCommerceTime(
                    record.next_expires_at,
                    'YYYY-MM-DD HH:mm:ss',
                  )
                }}
              </div>
            </div>
            <span
              v-if="!record.current_product_name && !record.next_product_name"
              class="text-muted-foreground"
            >
              {{ record.service ? '暂无生效或待生效时段' : '—' }}
            </span>
          </template>
          <template v-else-if="column.key === 'order'">
            <span class="break-all font-mono text-xs">{{
              record.latest_order
            }}</span>
          </template>
          <template v-else-if="column.key === 'action'">
            <Button
              v-if="canViewOrders"
              :disabled="loading"
              type="link"
              @click="showOrder(record.id)"
            >
              查看订单
            </Button>
            <span v-else>—</span>
          </template>
        </template>
      </Table>
      <OrderDetail
        v-if="target && canViewOrders"
        :key="target.latest_order"
        :target="{
          public_id: target.latest_order,
          bot: target.bot,
          telegram_bot_id: target.telegram_bot_id,
          telegram_user_id: target.telegram_user_id,
        }"
        @close="target = undefined"
        @updated="refresh"
      />
    </Card>
  </ManagementPage>
</template>

<style scoped>
.term {
  overflow-wrap: anywhere;
}
.term + .term {
  padding-top: 0.5rem;
  margin-top: 0.5rem;
  border-top: 1px solid var(--bot-border);
}
</style>
