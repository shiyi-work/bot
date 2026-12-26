<script lang="ts" setup>
import type { EntityOption } from '../use-entity-options';

import type { CommerceCurrency } from '#/api/commerce';
import type {
  CommerceProduct,
  NewProduct,
  ProductFields,
  ProductKind,
} from '#/api/commerce-products';
import type { CommerceService } from '#/api/commerce-services';

import {
  computed,
  onBeforeUnmount,
  onMounted,
  reactive,
  shallowRef,
  watch,
} from 'vue';

import {
  Alert,
  Button,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Spin,
  Switch,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  createCommerceProductApi,
  getCommerceProductApi,
  getNextProductSlotApi,
  updateCommerceProductApi,
} from '#/api/commerce-products';
import { useAuthStore } from '#/store';

import { isCommerceAmount } from './commerce-amount';
import { createRequestId } from './commerce-request-id';
import ProductBotSelect from './product-bot-select.vue';
import { serviceBlocker, useServiceAccess } from './product-service-access';
import ProductServices from './product-services.vue';

const props = defineProps<{
  initialBot?: EntityOption;
  initialService?: CommerceService;
  target?: CommerceProduct;
}>();
const emit = defineEmits<{
  close: [];
  refresh: [];
  saved: [CommerceProduct];
}>();
const auth = useAuthStore();
const viewer = auth.session?.user?.id;
const serviceAccess = useServiceAccess();
const allowed = computed(
  () =>
    auth.session?.user?.id === viewer &&
    auth.can('commerce.products.manage') &&
    (!props.target?.service || serviceAccess.value),
);
const lifetime = new AbortController();
const current = shallowRef<CommerceProduct>();
const bot = shallowRef(props.initialBot);
const service = shallowRef(props.initialService);
const picking = shallowRef(false);
const maxRow = 2_147_483_647;
const maxPosition = 8;
const draft = reactive({
  cdk_enabled: false,
  currency: 'USDT' as CommerceCurrency,
  days: props.initialService ? '1' : '30',
  description: '',
  enabled: !props.initialService,
  kind: (props.initialService ? 'subscription' : 'ordinary') as ProductKind,
  name: '',
  position: undefined as number | undefined,
  price: '',
  reminderLimit: '',
  row: undefined as number | undefined,
  stock: '',
});
const loading = shallowRef(false);
const slotLoading = shallowRef(false);
const saving = shallowRef(false);
const error = shallowRef('');
const stale = shallowRef(false);
const replay = shallowRef<NewProduct>();
const locked = computed(() => saving.value || stale.value || !!replay.value);
const subscription = computed(() => draft.kind === 'subscription');
const attempted = shallowRef(false);
const serviceKind = computed(
  () => current.value?.service_kind ?? service.value?.kind,
);
const linked = computed(() => !!current.value?.service || !!service.value);
const blocked = computed(() => {
  if (current.value) return serviceBlocker(current.value);
  if (service.value?.kind === 'external') return '外部服务待接入';
  if (service.value && !service.value.enabled) return '服务已停用';
  return '';
});

function chooseService(item?: CommerceService) {
  if (locked.value || props.target || !serviceAccess.value) return;
  if (item && item.bot !== bot.value?.value) return;
  service.value = item;
  picking.value = false;
  draft.enabled = false;
  draft.reminderLimit = '';
  draft.cdk_enabled = false;
}

watch(
  () => draft.kind,
  () => {
    if (!props.target && !subscription.value && service.value) chooseService();
  },
);

// 数字输入框默认在失焦时把越界值改成边界值，位置无效时应由用户重新指定。
function parseCoordinate(text: string, max: number) {
  const value = Number(text);
  return /^\d+$/.test(text) && value >= 1 && value <= max ? value : '';
}

watch(
  () => bot.value?.value,
  async (selected, previous, onCleanup) => {
    if (props.target || !allowed.value) return;
    if (previous && service.value) chooseService();
    draft.row = undefined;
    draft.position = undefined;
    error.value = '';
    slotLoading.value = !!selected;
    if (!selected) return;
    const controller = new AbortController();
    onCleanup(() => controller.abort());
    const { signal } = controller;
    try {
      const slot = await getNextProductSlotApi(selected, signal);
      if (signal.aborted) return;
      if (slot.bot !== selected) throw new Error('商品位置与所选机器人不一致');
      draft.row = slot.row;
      draft.position = slot.position;
    } catch {
      if (!signal.aborted)
        error.value = '默认位置加载失败，请手动填写行号和列号。';
    } finally {
      if (!signal.aborted) slotLoading.value = false;
    }
  },
  { immediate: true },
);

function isValidOptionalInteger(value: string) {
  return (
    value === '' || (/^\d+$/.test(value) && Number(value) <= 2_147_483_647)
  );
}

const validation = computed(() => {
  if (!bot.value) return '请选择所属机器人。';
  if (!draft.name.trim()) return '请输入商品名称。';
  if (!parseCoordinate(String(draft.row), maxRow)) {
    return '行号应为 1 至 2147483647 的整数。';
  }
  if (!parseCoordinate(String(draft.position), maxPosition)) {
    return '列号应为 1 至 8 的整数。';
  }
  if (
    subscription.value &&
    (!/^\d{1,4}$/.test(draft.days) ||
      Number(draft.days) < 1 ||
      Number(draft.days) > 3650)
  ) {
    return '每份订阅天数应为 1 至 3650 的整数。';
  }
  if (!isCommerceAmount(draft.price.trim())) {
    return '价格须大于 0，最多保留 6 位小数，不能超过 9223372036854.775807。';
  }
  if (!isValidOptionalInteger(draft.stock)) {
    return '库存请留空或填写 0 至 2147483647 的整数。';
  }
  if (linked.value) {
    if (!subscription.value || !serviceAccess.value)
      return '当前账号无法管理订阅服务，请重新登录。';
    if (service.value && service.value.bot !== bot.value.value)
      return '请重新选择当前机器人的服务。';
    if (
      serviceKind.value === 'reminder' &&
      !parseCoordinate(draft.reminderLimit, 10_000)
    )
      return '同时启用的提醒上限应为 1 至 10000 的整数。';
    if (blocked.value && draft.enabled)
      return `${blocked.value}，仅可保存下架套餐。`;
    if (serviceKind.value === 'external' && draft.cdk_enabled)
      return '外部服务暂不支持商品码兑换。';
  }
  if (
    draft.stock !== '' &&
    Number(draft.stock) < (current.value?.reserved_stock ?? 0)
  )
    return '库存不能低于已预留的份数。';
  return '';
});

const fields = computed<ProductFields>(() => ({
  ...(current.value || draft.cdk_enabled
    ? { cdk_enabled: draft.cdk_enabled }
    : {}),
  currency: draft.currency,
  description: draft.description.trim(),
  enabled: draft.enabled,
  name: draft.name.trim(),
  position: Number(draft.position),
  price: draft.price.trim(),
  ...(serviceKind.value === 'reminder'
    ? { reminder_limit: Number(draft.reminderLimit) }
    : {}),
  row: Number(draft.row),
  stock: draft.stock === '' ? null : Number(draft.stock),
  subscription_days: subscription.value ? Number(draft.days) : 0,
}));

async function load() {
  const target = props.target;
  if (!target || !allowed.value || loading.value || saving.value) return;
  loading.value = true;
  error.value = '';
  attempted.value = false;
  try {
    const product = await getCommerceProductApi(target.id, lifetime.signal);
    if (lifetime.signal.aborted) return;
    if (
      product.id !== target.id ||
      product.bot !== target.bot ||
      (product.service ?? null) !== (target.service ?? null) ||
      !product.version
    ) {
      throw new BotApiError(
        undefined,
        '商品或机器人与所选记录不一致，请关闭并刷新列表。',
      );
    }
    current.value = product;
    bot.value = {
      value: product.bot,
      label: `${product.bot_name} · #${product.bot}`,
    };
    Object.assign(draft, {
      cdk_enabled: product.cdk_enabled,
      currency: product.currency,
      days: String(product.subscription_days || 30),
      description: product.description,
      enabled: product.enabled,
      kind: product.subscription_days ? 'subscription' : 'ordinary',
      name: product.name,
      position: product.position,
      price: product.price,
      reminderLimit: String(product.reminder_limit ?? ''),
      row: product.row,
      stock: product.stock === null ? '' : String(product.stock),
    });
    stale.value = false;
  } catch (cause) {
    error.value = botApiErrorMessage(cause, '商品加载失败，请重试。');
  } finally {
    loading.value = false;
  }
}

async function save() {
  if (
    !allowed.value ||
    lifetime.signal.aborted ||
    loading.value ||
    slotLoading.value ||
    saving.value ||
    stale.value
  )
    return;
  attempted.value = true;
  error.value = '';
  if (validation.value || !bot.value || (props.target && !current.value))
    return;
  saving.value = true;
  const previous = current.value;
  const selected = bot.value.value;
  try {
    let result: CommerceProduct;
    if (previous) {
      result = await updateCommerceProductApi(previous, fields.value);
    } else {
      // 结果未知时冻结请求体，重试沿用同一个编号，避免重复创建商品。
      replay.value ??= {
        ...fields.value,
        bot: selected,
        request_id: createRequestId(),
        ...(service.value ? { service: service.value.id } : {}),
      };
      result = await createCommerceProductApi(replay.value);
    }
    if (lifetime.signal.aborted || !allowed.value) return;
    if (
      !result.version ||
      !result.id ||
      result.bot !== selected ||
      (result.service ?? null) !==
        (previous?.service ?? service.value?.id ?? null) ||
      (previous && result.id !== previous.id)
    ) {
      throw new Error('商品保存结果与目标不一致');
    }
    emit('saved', result);
  } catch (cause) {
    if (lifetime.signal.aborted || !allowed.value) return;
    if (
      cause instanceof BotApiError &&
      (cause.status === 400 || (!previous && cause.status === 404))
    ) {
      replay.value = undefined;
      error.value = botApiErrorMessage(cause, '请核对商品信息。');
    } else if (previous) {
      stale.value = true;
      error.value =
        cause instanceof BotApiError && cause.status === 409
          ? '商品或库存已变化，请重新加载后核对。重新加载会替换当前草稿。'
          : botApiErrorMessage(cause, '未能确认保存结果，请重新加载核对。');
      emit('refresh');
    } else {
      error.value = botApiErrorMessage(
        cause,
        '未能确认添加结果。请重试原请求，或关闭后先核对商品列表。',
      );
    }
  } finally {
    saving.value = false;
  }
}

function close() {
  if (saving.value) return;
  if (replay.value) emit('refresh');
  emit('close');
}

onMounted(load);
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <Modal
    v-if="allowed"
    open
    :title="target ? '编辑商品' : '添加商品'"
    :width="560"
    :closable="!saving"
    :keyboard="!saving"
    :mask-closable="false"
    @cancel="close"
  >
    <Spin v-if="loading" class="block py-12" />
    <div v-else class="editor">
      <template v-if="!target || current">
        <div class="field">
          <span>所属机器人</span>
          <div v-if="current || initialService" class="break-all font-medium">
            {{ bot?.label }}
          </div>
          <ProductBotSelect v-else v-model="bot" :disabled="locked" />
        </div>
        <div class="field">
          <label for="product-name">商品名称</label>
          <Input
            id="product-name"
            v-model:value="draft.name"
            aria-label="商品名称"
            autocomplete="off"
            :disabled="locked"
            :maxlength="128"
            placeholder="在商城中显示的名称"
          />
        </div>
        <div class="field">
          <div class="grid grid-cols-2 gap-x-4">
            <div class="field">
              <label for="product-row">行号</label>
              <InputNumber
                id="product-row"
                v-model:value="draft.row"
                class="w-full"
                inputmode="numeric"
                aria-label="行号"
                aria-describedby="product-slot-hint"
                :disabled="locked || !bot || slotLoading"
                :min="1"
                :max="maxRow"
                :parser="(text) => parseCoordinate(text, maxRow)"
              />
            </div>
            <div class="field">
              <label for="product-position">列号</label>
              <InputNumber
                id="product-position"
                v-model:value="draft.position"
                class="w-full"
                inputmode="numeric"
                aria-label="列号"
                aria-describedby="product-slot-hint"
                :disabled="locked || !bot || slotLoading"
                :min="1"
                :max="maxPosition"
                :parser="(text) => parseCoordinate(text, maxPosition)"
              />
            </div>
          </div>
          <span id="product-slot-hint" class="hint" aria-live="polite">{{
            slotLoading
              ? '正在获取默认位置…'
              : '行号越小越靠前，同一行的商品按列号从小到大并排显示。'
          }}</span>
        </div>
        <div class="field">
          <span>商品类型</span>
          <Segmented
            v-model:value="draft.kind"
            aria-label="商品类型"
            role="radiogroup"
            block
            :disabled="locked || !!target || !!initialService"
            :options="[
              { label: '普通商品', value: 'ordinary' },
              { label: '订阅套餐', value: 'subscription' },
            ]"
          />
          <span v-if="!target" class="hint"
            >保存后无法更换机器人或商品类型。</span
          >
        </div>
        <div
          v-if="subscription && (linked || (!target && serviceAccess))"
          class="field"
        >
          <span>关联服务</span>
          <div class="flex flex-wrap items-center gap-2">
            <strong v-if="linked" class="break-all">{{
              current?.service_name ?? service?.name
            }}</strong>
            <span v-else class="hint">未绑定时只记录订阅期限。</span>
            <Button
              v-if="!target && !initialService"
              size="small"
              :disabled="locked || !bot"
              @click="picking = true"
            >
              {{ service ? '更换服务' : '选择服务' }}
            </Button>
          </div>
          <span v-if="linked" class="hint"
            >保存后不能更换服务。新套餐默认下架，可在商品列表中批量上架。</span
          >
          <Alert
            v-if="blocked"
            type="info"
            show-icon
            :message="`${blocked}，仅可保存下架套餐。`"
          />
        </div>
        <div v-if="subscription && serviceKind === 'reminder'" class="field">
          <label for="product-reminder-limit">同时启用的提醒上限</label>
          <Input
            id="product-reminder-limit"
            v-model:value="draft.reminderLimit"
            aria-label="同时启用的提醒上限"
            inputmode="numeric"
            addon-after="条"
            :disabled="locked"
            placeholder="1–10000"
          />
          <span class="hint"
            >每名买家在此机器人下独立计数。续订延长时间，额度不叠加，改额不影响已购时段。</span
          >
        </div>
        <div v-if="subscription" class="field">
          <label for="product-days">每份订阅天数</label>
          <Input
            id="product-days"
            v-model:value="draft.days"
            inputmode="numeric"
            aria-label="每份订阅天数"
            addon-after="天"
            :disabled="locked"
            placeholder="1–3650"
          />
          <span class="hint"
            >未到期续订从原到期时间延长，已过期从本次购买时间起算。修改天数只影响新订单。</span
          >
        </div>
        <div class="field-pair">
          <div class="field">
            <label for="product-price">单价</label>
            <Input
              id="product-price"
              v-model:value="draft.price"
              aria-label="单价"
              inputmode="decimal"
              :disabled="locked"
              placeholder="最多 6 位小数"
            >
              <template #addonAfter>
                <Select
                  v-model:value="draft.currency"
                  aria-label="计价币种"
                  class="w-24"
                  :disabled="locked"
                  :options="[{ value: 'USDT' }, { value: 'TRX' }]"
                />
              </template>
            </Input>
          </div>
          <div class="field">
            <label for="product-stock">库存</label>
            <Input
              id="product-stock"
              v-model:value="draft.stock"
              inputmode="numeric"
              aria-label="库存"
              :disabled="locked"
              placeholder="留空不限，0 表示售罄"
            />
            <span v-if="current?.reserved_stock" class="hint"
              >已预留 {{ current.reserved_stock }} 份</span
            >
          </div>
        </div>
        <div class="field">
          <label for="product-description"
            >商品描述 <span class="hint">选填</span></label
          >
          <Input.TextArea
            id="product-description"
            v-model:value="draft.description"
            :disabled="locked"
            aria-label="商品描述"
            :rows="2"
            :maxlength="500"
            placeholder="说明商品内容、使用方式或服务范围"
          />
        </div>
        <div class="flex items-center gap-2">
          <Switch
            v-model:checked="draft.enabled"
            aria-label="上架销售"
            :disabled="locked || (!!blocked && !draft.enabled)"
          />
          上架销售
          <Switch
            v-model:checked="draft.cdk_enabled"
            aria-label="商品码兑换"
            :disabled="locked || serviceKind === 'external'"
            class="ml-4"
          />
          商品码兑换
        </div>
      </template>
      <Alert
        v-if="error || (attempted && validation)"
        show-icon
        type="error"
        :message="error || validation"
      />
    </div>
    <template #footer>
      <Button :disabled="saving" @click="close">取消</Button>
      <Button
        v-if="target && (!current || stale)"
        :loading="loading"
        type="primary"
        @click="load"
        >重新加载</Button
      >
      <Button
        v-else
        type="primary"
        :loading="saving"
        :disabled="slotLoading"
        @click="save"
      >
        {{ replay && !saving ? '重试原请求' : '保存' }}
      </Button>
    </template>
  </Modal>
  <ProductServices
    v-if="picking && bot && allowed && serviceAccess"
    picking
    :initial-bot="bot"
    @close="picking = false"
    @choose="chooseService"
    @changed="emit('refresh')"
  />
</template>

<style scoped>
.editor,
.field,
.field-pair {
  display: grid;
  gap: 0.875rem;
  min-width: 0;
}
.editor {
  padding-block: 0.75rem;
}
.field {
  gap: 0.375rem;
}
.hint {
  font-size: 0.8125rem;
  color: var(--bot-muted);
}
.field-pair {
  grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr);
}
@media (max-width: 520px) {
  .field-pair {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
