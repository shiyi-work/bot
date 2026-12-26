<script lang="ts" setup>
import type { OrderHandlingState } from '#/api/commerce';
import type { CommerceOrder } from '#/api/commerce-orders';

import { computed, onBeforeUnmount, onMounted, shallowRef, watch } from 'vue';

import { ShoppingCart } from '@vben/icons';

import { Alert, Button, Modal, Spin, Tag } from 'ant-design-vue';

import { botApiErrorMessage } from '#/api/bot-api-error';
import {
  deliverCommerceOrderApi,
  getCommerceOrderApi,
} from '#/api/commerce-orders';
import { useAuthStore } from '#/store';

import {
  formatCommerceTime,
  orderStatus,
  paymentLabel,
} from './commerce-display';
import CommerceLedger from './commerce-ledger.vue';
import OrderHandling from './order-handling.vue';

type OrderTarget = Partial<
  Pick<CommerceOrder, 'handling_status' | 'hold_status' | 'status'>
> &
  Pick<
    CommerceOrder,
    'bot' | 'public_id' | 'telegram_bot_id' | 'telegram_user_id'
  >;
const props = defineProps<{ target: OrderTarget }>();
const emit = defineEmits<{ close: []; updated: [] }>();
const auth = useAuthStore();
const viewerId = auth.session?.user?.id;
const canDeliver = computed(() => auth.can('commerce.orders'));
const canRead = computed(
  () =>
    auth.session?.user?.id === viewerId &&
    (auth.can('commerce.orders.read') || canDeliver.value),
);
const detail = shallowRef<CommerceOrder>();
const isCdk = computed(() => detail.value?.payment_channel === 'cdk');
const debited = computed(
  () =>
    !isCdk.value &&
    (detail.value?.status === 'paid' || detail.value?.status === 'delivered'),
);
const manualDelivery = computed(
  () =>
    canDeliver.value &&
    detail.value?.status === 'paid' &&
    !detail.value.service,
);
const loading = shallowRef(false);
const confirming = shallowRef(false);
const saving = shallowRef(false);
const handlingBusy = shallowRef(false);
const busy = computed(() => saving.value || handlingBusy.value);
const error = shallowRef('');
const lifetime = new AbortController();

function matchesTarget(order: CommerceOrder) {
  return (
    order.public_id === props.target.public_id &&
    order.bot === props.target.bot &&
    order.telegram_bot_id === props.target.telegram_bot_id &&
    order.telegram_user_id === props.target.telegram_user_id
  );
}

async function refresh() {
  if (!canRead.value || busy.value || loading.value) return;
  loading.value = true;
  confirming.value = false;
  error.value = '';
  try {
    const order = await getCommerceOrderApi(
      props.target.public_id,
      lifetime.signal,
    );
    if (lifetime.signal.aborted) return;
    if (!matchesTarget(order)) {
      error.value = '订单或机器人与所选记录不一致，请关闭详情并刷新列表。';
      return;
    }
    const previous = detail.value ?? props.target;
    if (
      previous.status !== undefined &&
      (order.status !== previous.status ||
        order.hold_status !== previous.hold_status ||
        order.handling_status !== previous.handling_status)
    )
      emit('updated');
    detail.value = order;
  } catch (error_) {
    if (lifetime.signal.aborted) return;
    error.value = botApiErrorMessage(error_, '订单详情加载失败，请重试。');
  } finally {
    loading.value = false;
  }
}

function onHandled(update: OrderHandlingState) {
  if (lifetime.signal.aborted || !detail.value) return;
  detail.value = { ...detail.value, ...update };
  emit('updated');
}

async function deliver() {
  const order = detail.value;
  if (
    !canRead.value ||
    !manualDelivery.value ||
    !confirming.value ||
    busy.value ||
    loading.value ||
    !order
  )
    return;
  saving.value = true;
  try {
    const result = await deliverCommerceOrderApi(order);
    if (lifetime.signal.aborted) return;
    if (!matchesTarget(result) || result.status !== 'delivered') {
      error.value = '未能确认交付结果，请刷新订单核对。';
      return;
    }
    detail.value = result;
    emit('updated');
  } catch (error_) {
    // 请求超时后，服务端可能已经提交，先刷新状态再允许重新确认。
    if (!lifetime.signal.aborted) {
      error.value = botApiErrorMessage(
        error_,
        '未能确认交付结果，请刷新订单核对。',
      );
    }
  } finally {
    saving.value = false;
    confirming.value = false;
  }
}

watch(canRead, (allowed) => {
  if (!allowed) {
    lifetime.abort();
    detail.value = undefined;
    emit('close');
  }
});
watch(canDeliver, () => {
  confirming.value = false;
});
onMounted(refresh);
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <Modal
    v-if="canRead"
    open
    centered
    wrap-class-name="shop-order-dialog"
    :width="720"
    :closable="!busy"
    :keyboard="!busy"
    :mask-closable="!busy"
    @cancel="emit('close')"
  >
    <template #title>
      <span class="order-title">
        <ShoppingCart aria-hidden="true" class="size-5" />
        订单详情
      </span>
    </template>
    <Spin v-if="loading" class="block py-8" />
    <Alert v-else-if="error" :message="error" show-icon type="error" />
    <template v-else-if="detail">
      <table class="order-data facts" aria-label="订单信息">
        <tbody>
          <tr>
            <th scope="row">交易状态</th>
            <td>
              <Tag :color="orderStatus(detail.status).color">
                {{ orderStatus(detail.status).label }}
              </Tag>
            </td>
          </tr>
          <tr>
            <th scope="row">支付方式</th>
            <td>{{ paymentLabel(detail) }}</td>
          </tr>
          <tr v-if="detail.hold_status && detail.hold_amount != null">
            <th scope="row">
              {{
                detail.hold_status === 'manual' ||
                detail.hold_status === 'pending'
                  ? '当前冻结金额'
                  : '原冻结金额'
              }}
            </th>
            <td>{{ detail.hold_amount }} {{ detail.currency }}</td>
          </tr>
          <tr v-if="detail.handling_status">
            <th scope="row">人工处理</th>
            <td>
              <OrderHandling
                :record="detail"
                :disabled="confirming || saving"
                @busy-change="handlingBusy = $event"
                @updated="onHandled"
              />
              <p
                v-if="detail.hold_status === 'manual'"
                class="text-muted-foreground text-xs"
              >
                标记跟进进度不会结算或解冻。请由授权员工在「订阅异常待办」核实开通结果。
              </p>
            </td>
          </tr>
          <tr>
            <th scope="row">订单号</th>
            <td>
              <code>{{ detail.public_id }}</code>
            </td>
          </tr>
          <tr>
            <th scope="row">机器人</th>
            <td>{{ detail.bot_name }} · #{{ detail.bot }}</td>
          </tr>
          <tr>
            <th scope="row">Telegram 机器人 ID</th>
            <td>{{ detail.telegram_bot_id }}</td>
          </tr>
          <tr>
            <th scope="row">用户 ID</th>
            <td>{{ detail.telegram_user_id }}</td>
          </tr>
          <tr>
            <th scope="row">下单时间</th>
            <td>{{ formatCommerceTime(detail.created_at) }}</td>
          </tr>
          <tr v-if="detail.service">
            <th scope="row">订阅服务</th>
            <td>
              #{{ detail.service }}
              <span v-if="detail.reminder_limit">
                · 最多启用 {{ detail.reminder_limit }} 条提醒</span
              >
            </td>
          </tr>
          <tr v-if="detail.subscription_days">
            <th scope="row">本次订阅</th>
            <td>
              <div>
                {{ detail.subscription_days }} 天 ×
                {{ detail.quantity }} 份，合计
                {{ detail.subscription_days * detail.quantity }} 天
              </div>
              <div
                v-if="
                  detail.subscription_starts_at &&
                  detail.subscription_expires_at
                "
                class="text-muted-foreground text-xs tabular-nums"
              >
                {{ formatCommerceTime(detail.subscription_starts_at) }} 至
                {{ formatCommerceTime(detail.subscription_expires_at) }}
              </div>
              <span
                v-else-if="detail.status === 'pending'"
                class="text-muted-foreground text-xs"
              >
                待确认开通时间
              </span>
            </td>
          </tr>
          <tr v-if="detail.delivered_at">
            <th scope="row">交付时间</th>
            <td>{{ formatCommerceTime(detail.delivered_at) }}</td>
          </tr>
        </tbody>
      </table>
      <table class="order-data purchase" aria-label="商品明细">
        <thead>
          <tr>
            <th scope="col">商品</th>
            <th scope="col">单价</th>
            <th scope="col">数量</th>
            <th scope="col">
              {{ isCdk ? '商品价值' : debited ? '实付金额' : '订单金额' }}
            </th>
          </tr>
        </thead>
        <tbody>
          <tr>
            <td>{{ detail.product_name }}</td>
            <td>{{ detail.unit_price }} {{ detail.currency }}</td>
            <td>{{ detail.quantity }}</td>
            <td>
              <strong>{{ detail.total }} {{ detail.currency }}</strong>
            </td>
          </tr>
        </tbody>
        <tfoot v-if="debited && detail.ledger !== undefined">
          <tr>
            <th scope="row">余额流水</th>
            <td colspan="3">
              <CommerceLedger :ledger="detail.ledger" />
            </td>
          </tr>
        </tfoot>
      </table>
      <Alert
        v-if="confirming && manualDelivery"
        class="mt-3"
        show-icon
        type="warning"
        :message="`已向用户 ${detail.telegram_user_id} 交付「${detail.product_name}」× ${detail.quantity}？`"
        description="确认后将记录交付时间，无法撤销。此操作不会自动发货。"
      />
    </template>
    <template #footer>
      <template v-if="confirming && manualDelivery">
        <Button :disabled="saving" @click="confirming = false">取消</Button>
        <Button type="primary" :loading="saving" @click="deliver">
          确认已交付
        </Button>
      </template>
      <template v-else>
        <Button :disabled="handlingBusy" @click="emit('close')">关闭</Button>
        <Button :loading="loading" :disabled="handlingBusy" @click="refresh">
          刷新订单
        </Button>
        <Button
          v-if="manualDelivery && !error && !loading"
          type="primary"
          :disabled="handlingBusy"
          @click="confirming = true"
        >
          标记交付
        </Button>
      </template>
    </template>
  </Modal>
</template>

<style>
.shop-order-dialog .ant-modal-content {
  display: flex;
  flex-direction: column;
  max-height: calc(100dvh - 2rem);
  padding: 0;
  overflow: hidden;
  color: var(--bot-ink);
  background: var(--bot-surface);
  border: 1px solid var(--bot-border);
  border-radius: 1rem;
}
.shop-order-dialog .ant-modal-header {
  padding: 1.125rem 1.375rem;
  margin: 0;
  background: transparent;
}
.shop-order-dialog .ant-modal-body {
  min-height: 0;
  padding: 0 1.375rem;
  overflow-y: auto;
  overscroll-behavior: contain;
}
.shop-order-dialog .ant-modal-footer {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  justify-content: flex-end;
  padding: 1rem 1.375rem;
  margin: 0;
}
.shop-order-dialog .ant-modal-footer .ant-btn {
  margin: 0;
}
@media (max-width: 540px) {
  .shop-order-dialog
    :is(.ant-modal-header, .ant-modal-body, .ant-modal-footer) {
    padding-inline: 0.875rem;
  }
}
</style>

<style scoped>
.order-title {
  display: flex;
  gap: 0.625rem;
  align-items: center;
  font-size: 1.0625rem;
  font-weight: 600;
  color: var(--bot-ink);
}
.order-title svg {
  color: var(--bot-accent);
}
.order-data {
  width: 100%;
  overflow: hidden;
  font-size: 0.875rem;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
  table-layout: fixed;
  border: 1px solid var(--bot-border);
  border-collapse: separate;
  border-spacing: 0;
  border-radius: 0.75rem;
}
.order-data :is(th, td) {
  padding: 0.625rem 1rem;
  text-align: left;
  vertical-align: middle;
}
.order-data th {
  font-size: 0.8125rem;
  font-weight: 500;
  color: var(--bot-muted);
  background: var(--bot-canvas);
}
.order-data :is(th, td) + td,
.order-data th + th {
  border-inline-start: 1px solid var(--bot-border);
}
.order-data tr + tr > *,
.purchase :is(tbody, tfoot) tr > * {
  border-top: 1px solid var(--bot-border);
}
.facts th {
  width: 10.5rem;
}
.facts code {
  font-size: 0.8125rem;
  user-select: all;
}
.purchase {
  margin-top: 1rem;
}
.purchase thead th:first-child {
  width: 32%;
}
.purchase thead th:nth-child(3) {
  width: 12%;
}
.purchase :is(thead, tbody) tr > :not(:first-child) {
  text-align: right;
}
.purchase :is(thead, tbody) tr > :nth-child(3) {
  text-align: center;
}
.purchase tbody strong {
  font-size: 1rem;
}
.purchase tfoot :deep(.tabular-nums) {
  display: flex;
  flex-wrap: wrap;
  gap: 0.125rem 1rem;
  align-items: baseline;
  justify-content: space-between;
}
@media (max-width: 540px) {
  .order-data :is(th, td) {
    padding: 0.5rem;
    font-size: 0.8125rem;
  }
  .facts th {
    width: 30%;
  }
  .purchase thead th:first-child {
    width: 29%;
  }
  .purchase thead th:nth-child(3) {
    width: 16%;
  }
  .purchase tbody strong {
    font-size: 0.875rem;
  }
}
</style>
