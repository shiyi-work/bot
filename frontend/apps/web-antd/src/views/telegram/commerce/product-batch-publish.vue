<script lang="ts" setup>
import type {
  CommerceProduct,
  ProductPublication,
} from '#/api/commerce-products';

import { computed, onBeforeUnmount, shallowRef } from 'vue';

import { Alert, Button, Modal, message } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { publishCommerceProductsApi } from '#/api/commerce-products';
import { useAuthStore } from '#/store';

import { createRequestId } from './commerce-request-id';
import { canPublishInBatch, useServiceAccess } from './product-service-access';

const props = defineProps<{ products: CommerceProduct[] }>();
const emit = defineEmits<{ cancel: []; refresh: [] }>();
const auth = useAuthStore();
const viewer = auth.session?.user?.id;
const access = useServiceAccess();
const saving = shallowRef(false);
const stale = shallowRef(false);
const error = shallowRef('');
const request = shallowRef<ProductPublication>();
const botCount = computed(
  () => new Set(props.products.map((item) => item.bot)).size,
);
let active = true;
function allowed() {
  return active && access.value && viewer === auth.session?.user?.id;
}
function cancel() {
  if (saving.value) return;
  if (request.value || stale.value) emit('refresh');
  else emit('cancel');
}
async function submit() {
  if (!allowed() || stale.value || saving.value || !props.products.length)
    return;
  if (!props.products.every(canPublishInBatch)) {
    stale.value = true;
    error.value = '所选套餐已不符合上架条件，请重新选择。';
    return;
  }
  saving.value = true;
  error.value = '';
  try {
    // 结果未知时重用原始编号与版本，避免重复执行或覆盖销售后的库存。
    request.value ??= {
      request_id: createRequestId(),
      items: props.products.map(({ bot, id, version }) => ({
        id,
        bot,
        version,
      })),
    };
    const { published, replayed } = await publishCommerceProductsApi(
      request.value,
    );
    if (!allowed()) return;
    const ids = new Set(published);
    if (
      published.length !== props.products.length ||
      props.products.some((item) => !ids.has(item.id))
    )
      throw new Error('批量结果与所选套餐不一致');
    message.success(
      replayed
        ? '已核对原上架请求，请查看当前销售状态。'
        : `已同时上架 ${published.length} 款套餐`,
    );
    emit('refresh');
  } catch (cause) {
    if (!allowed()) return;
    stale.value =
      cause instanceof BotApiError &&
      [400, 403, 404, 409].includes(cause.status ?? 0);
    error.value = stale.value
      ? botApiErrorMessage(cause, '商品、权限或库存已变化，请刷新后重新选择。')
      : '上架结果尚未确认。可重试原请求，或关闭后核对最新列表。';
  } finally {
    saving.value = false;
  }
}
onBeforeUnmount(() => {
  active = false;
});
</script>

<template>
  <Modal
    open
    title="确认批量上架"
    :width="650"
    :closable="!saving"
    :keyboard="!saving"
    :mask-closable="false"
    @cancel="cancel"
  >
    <p class="py-2">
      即将在 {{ botCount }} 台机器人上公开销售
      {{ products.length }} 款套餐。所有套餐通过校验后同时生效。
    </p>
    <ul class="max-h-[50vh] overflow-y-auto">
      <li v-for="item in products" :key="item.id" class="batch-item">
        <div class="flex flex-wrap items-baseline justify-between gap-1">
          <strong>{{ item.name }} · #{{ item.id }}</strong>
          <span class="font-medium tabular-nums"
            >{{ item.price }} {{ item.currency }}</span
          >
        </div>
        <div>
          {{ item.bot_name }} · #{{ item.bot }}　{{ item.service_name }}
        </div>
        <div class="text-muted-foreground">
          每份 {{ item.subscription_days }} 天 · 同时
          {{ item.reminder_limit }} 条 · 库存 {{ item.stock ?? '不限' }}
          <span v-if="item.reserved_stock"
            >（已预留 {{ item.reserved_stock }} 份）</span
          >
        </div>
      </li>
    </ul>
    <Alert
      v-if="error"
      class="mt-3"
      show-icon
      type="warning"
      :message="error"
    />
    <template #footer>
      <Button :disabled="saving" @click="cancel">{{
        request || stale ? '关闭并刷新' : '取消'
      }}</Button>
      <Button v-if="!stale" type="primary" :loading="saving" @click="submit">
        {{ request && !saving ? '重试原请求' : '确认上架全部' }}
      </Button>
    </template>
  </Modal>
</template>

<style scoped>
.batch-item {
  padding-block: 0.75rem;
  line-height: 1.6;
  overflow-wrap: anywhere;
  border-bottom: 1px solid var(--bot-border);
}
</style>
