<script lang="ts" setup>
import type { EntityOption } from '../use-entity-options';

import type { CommerceProduct, ProductKind } from '#/api/commerce-products';
import type { CommerceService } from '#/api/commerce-services';

import {
  computed,
  onActivated,
  onBeforeUnmount,
  onDeactivated,
  shallowReactive,
  shallowRef,
  watch,
} from 'vue';

import {
  Alert,
  Button,
  Card,
  Checkbox,
  Empty,
  message,
  Modal,
  Pagination,
  Popconfirm,
  Select,
  Spin,
  Switch,
  Tag,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { COMMERCE_PAGE_SIZE } from '#/api/commerce';
import {
  getCommerceProductsApi,
  updateCommerceProductApi,
} from '#/api/commerce-products';
import { useAuthStore } from '#/store';

import ListSearchToolbar from '../components/list-search-toolbar.vue';
import ManagementPage from '../components/management-page.vue';
import { useLatestList } from '../use-latest-list';
import CdkCodeList from './cdk-code-list.vue';
import CdkIssueAction from './cdk-issue-action.vue';
import ProductBatchPublish from './product-batch-publish.vue';
import ProductBotSelect from './product-bot-select.vue';
import ProductEditor from './product-editor.vue';
import {
  canPublishInBatch,
  serviceBlocker,
  useServiceAccess,
} from './product-service-access';
import ProductServices from './product-services.vue';

const auth = useAuthStore();
const allowed = computed(() => auth.can('commerce.products.manage'));
const serviceAccess = useServiceAccess();
const servicesOpen = shallowRef(false);
const selected = shallowReactive(new Map<number, CommerceProduct>());
const publication = shallowRef<CommerceProduct[]>();
const bot = shallowRef<EntityOption>();
const kind = shallowRef<ProductKind>();
const status = shallowRef<'disabled' | 'enabled'>();
const keyword = shallowRef('');
const appliedKeyword = shallowRef('');
const filtered = computed(
  () => bot.value || kind.value || status.value || appliedKeyword.value,
);
const editor = shallowRef<{
  service?: CommerceService;
  target?: CommerceProduct;
}>();
const cdkHistory = shallowRef<CommerceProduct>();
const pending = shallowReactive(new Set<number>());
const changeError = shallowRef('');
let session = 0;
let inactive = false;

const { clear, failure, items, load, loading, pagination } = useLatestList(
  async (params, signal) => {
    const selected = bot.value?.value;
    const result = await getCommerceProductsApi(
      {
        ...params,
        bot: selected,
        enabled: status.value ? status.value === 'enabled' : undefined,
        kind: kind.value,
        search: appliedKeyword.value || undefined,
      },
      signal,
    );
    if (
      selected &&
      result.results.some((product) => product.bot !== selected)
    ) {
      throw new BotApiError(undefined, '商品与所选机器人不一致，请刷新。');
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
  changeError.value = '';
  if (allowed.value) return load();
}

function selectForPublication(item: CommerceProduct) {
  if (
    !serviceAccess.value ||
    loading.value ||
    pending.has(item.id) ||
    !items.value.includes(item)
  )
    return;
  if (selected.delete(item.id)) return;
  if (canPublishInBatch(item) && selected.size < 100)
    selected.set(item.id, item);
}

function resetPublication() {
  selected.clear();
  publication.value = undefined;
}

function reloadProducts() {
  resetPublication();
  void refresh();
}

function addPackage(service: CommerceService) {
  if (!serviceAccess.value) return;
  servicesOpen.value = false;
  editor.value = { service };
}

function editable(product: CommerceProduct) {
  return (
    !loading.value &&
    !pending.has(product.id) &&
    (!product.service || serviceAccess.value)
  );
}

function search() {
  clear();
  pagination.page = 1;
  appliedKeyword.value = keyword.value.trim();
  return refresh();
}

function reset() {
  bot.value = undefined;
  keyword.value = '';
  kind.value = undefined;
  status.value = undefined;
  return search();
}

function changePage(page: number, size: number) {
  pagination.page = size === pagination.pageSize ? page : 1;
  pagination.pageSize = size;
  return refresh();
}

function saved(product: CommerceProduct) {
  selected.delete(product.id);
  const created = !editor.value?.target;
  editor.value = undefined;
  if (created) pagination.page = 1;
  message.success(`「${product.name}」已${created ? '添加' : '保存'}`);
  return refresh();
}

async function toggle(
  product: CommerceProduct,
  field: 'cdk_enabled' | 'enabled',
) {
  if (
    !allowed.value ||
    inactive ||
    !editable(product) ||
    (field === 'enabled' && !product.enabled && serviceBlocker(product)) ||
    (field === 'cdk_enabled' && product.service_kind === 'external') ||
    !items.value.includes(product)
  )
    return;
  const owner = session;
  selected.delete(product.id);
  const enabled = !product[field];
  pending.add(product.id);
  changeError.value = '';
  try {
    const result = await updateCommerceProductApi(product, {
      [field]: enabled,
    });
    if (
      result.id !== product.id ||
      result.bot !== product.bot ||
      result[field] !== enabled
    ) {
      throw new Error('商品状态与提交内容不一致');
    }
  } catch (error) {
    if (owner !== session) return;
    changeError.value = botApiErrorMessage(
      error,
      field === 'enabled'
        ? '未能确认上下架结果，请核对最新商品状态。'
        : '未能确认商品码开关状态，请核对最新商品状态。',
    );
  } finally {
    if (owner === session) {
      pending.delete(product.id);
      // 超时也可能已经生效。重读当前筛选结果，避免重复使用旧库存版本。
      if (allowed.value && !inactive) await load();
    }
  }
}

function leave() {
  session++;
  pending.clear();
  editor.value = undefined;
  servicesOpen.value = false;
  resetPublication();
  cdkHistory.value = undefined;
  clear();
}

watch(
  [() => auth.session?.user?.id, allowed, serviceAccess],
  () => {
    leave();
    return reset();
  },
  { immediate: true },
);
watch(
  () => bot.value?.value,
  () => {
    cdkHistory.value = undefined;
  },
);

onBeforeUnmount(leave);
onDeactivated(() => {
  inactive = true;
  leave();
});
onActivated(() => {
  if (inactive) void refresh();
  inactive = false;
});
</script>

<template>
  <ManagementPage title="商品管理">
    <template v-if="allowed" #description>
      <p>
        同一服务可配置多档套餐。续订从原到期时间顺延，新的提醒额度在新时段生效。
      </p>
    </template>
    <Alert
      v-if="!allowed"
      show-icon
      type="warning"
      message="当前账号无权管理商品。"
    />
    <Card v-else :key="auth.session?.user?.id">
      <template #title>
        <div class="management-toolbar">
          <div class="management-toolbar-actions filters">
            <ProductBotSelect
              v-model="bot"
              filter
              class="w-48 max-w-full"
              @update:model-value="search"
            />
            <Select
              v-model:value="kind"
              allow-clear
              aria-label="商品类型"
              class="w-32"
              placeholder="全部类型"
              :options="[
                { label: '普通商品', value: 'ordinary' },
                { label: '订阅套餐', value: 'subscription' },
              ]"
              @change="search"
            />
            <Select
              v-model:value="status"
              allow-clear
              aria-label="商品状态"
              class="w-28"
              placeholder="全部状态"
              :options="[
                { label: '已上架', value: 'enabled' },
                { label: '已下架', value: 'disabled' },
              ]"
              @change="search"
            />
          </div>
          <ListSearchToolbar
            v-model="keyword"
            label="搜索商品"
            placeholder="商品名称或描述"
            @refresh="refresh"
            @reset="reset"
            @search="search"
          >
            <Button v-if="serviceAccess" @click="servicesOpen = true"
              >订阅服务</Button
            >
            <Button type="primary" @click="editor = {}">添加商品</Button>
          </ListSearchToolbar>
        </div>
      </template>
      <div v-if="serviceAccess && selected.size" class="batch-bar">
        <span>跨页已选 {{ selected.size }} 款套餐，最多 100 款</span>
        <Button size="small" @click="resetPublication">清空选择</Button>
        <Button
          type="primary"
          size="small"
          :disabled="loading || !!failure || pending.size > 0"
          @click="publication = [...selected.values()]"
          >批量上架</Button
        >
      </div>
      <Alert
        v-if="changeError"
        class="mb-3"
        show-icon
        type="warning"
        :message="changeError"
      />
      <Alert
        v-if="failure"
        show-icon
        type="error"
        :message="botApiErrorMessage(failure.cause, '商品加载失败，请重试。')"
      >
        <template #action>
          <Button size="small" :loading="loading" @click="refresh">重试</Button>
        </template>
      </Alert>
      <Spin v-else-if="loading && !items.length" class="block py-12" />
      <Empty
        v-else-if="!items.length"
        :image="Empty.PRESENTED_IMAGE_SIMPLE"
        :description="filtered ? '未找到符合条件的商品' : '暂无商品'"
      />
      <Spin v-else :spinning="loading">
        <table class="products" aria-label="商品列表">
          <thead>
            <tr>
              <th scope="col">商品</th>
              <th scope="col">机器人</th>
              <th scope="col">类型与天数</th>
              <th scope="col">单价</th>
              <th scope="col">可售库存</th>
              <th scope="col">行号</th>
              <th scope="col">列号</th>
              <th scope="col">状态</th>
              <th scope="col">商品码</th>
              <th scope="col" class="actions">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="item in items" :key="item.id + '-' + item.version">
              <td class="product">
                <Checkbox
                  v-if="serviceAccess && canPublishInBatch(item)"
                  :aria-label="`选中套餐 ${item.name} #${item.id}`"
                  :checked="selected.has(item.id)"
                  :disabled="
                    !editable(item) ||
                    (!selected.has(item.id) && selected.size >= 100)
                  "
                  class="mr-2"
                  @change="selectForPublication(item)"
                />
                <strong>{{ item.name }}</strong>
                <div
                  v-if="item.description"
                  class="line-clamp-2 text-muted-foreground text-xs"
                >
                  {{ item.description }}
                </div>
              </td>
              <td class="owner">{{ item.bot_name }} · #{{ item.bot }}</td>
              <td class="kind">
                <Tag v-if="item.subscription_days" color="processing"
                  >订阅套餐 · {{ item.subscription_days }} 天</Tag
                >
                <span v-else>普通商品</span>
                <div v-if="item.service" class="mt-1 text-xs">
                  {{ item.service_name }}
                  <span v-if="item.reminder_limit">
                    · {{ item.reminder_limit }} 条</span
                  >
                  <div v-if="serviceBlocker(item)" class="text-destructive">
                    {{ serviceBlocker(item) }}
                  </div>
                </div>
              </td>
              <td class="price">
                <strong>{{ item.price }}</strong> {{ item.currency }}
              </td>
              <td class="stock">
                <span class="mobile-label">可售库存 </span>
                <span
                  :class="{
                    'text-destructive':
                      item.stock === (item.reserved_stock ?? 0),
                  }"
                  >{{
                    item.stock === null
                      ? '不限'
                      : item.stock - (item.reserved_stock ?? 0)
                  }}</span
                >
                <div
                  v-if="item.reserved_stock"
                  class="text-muted-foreground text-xs"
                >
                  已预留 {{ item.reserved_stock }} / 实存
                  {{ item.stock ?? '不限' }}
                </div>
              </td>
              <td class="product-row">
                <span class="mobile-label">行号 </span>
                {{ item.row }}
              </td>
              <td class="product-position">
                <span class="mobile-label">列号 </span>
                {{ item.position }}
              </td>
              <td class="status">
                <Tag :color="item.enabled ? 'success' : 'default'">{{
                  item.enabled ? '已上架' : '已下架'
                }}</Tag>
              </td>
              <td class="cdk">
                <span class="mobile-label">商品码 </span>
                <Switch
                  :aria-label="`商品码兑换 ${item.name}`"
                  :checked="item.cdk_enabled"
                  :disabled="
                    !editable(item) || item.service_kind === 'external'
                  "
                  :loading="pending.has(item.id)"
                  @change="toggle(item, 'cdk_enabled')"
                />
                <CdkIssueAction
                  :bot="item.bot"
                  :telegram-bot-id="item.telegram_bot_id"
                  :product="item"
                  :enabled="item.cdk_enabled"
                  :disabled="!editable(item) || !!serviceBlocker(item)"
                />
                <Button
                  v-if="auth.can('commerce.orders.read')"
                  type="link"
                  size="small"
                  :disabled="loading || pending.has(item.id)"
                  @click="cdkHistory = item"
                  >管理</Button
                >
              </td>
              <td class="actions">
                <Button
                  type="link"
                  size="small"
                  :disabled="!editable(item)"
                  @click="editor = { target: item }"
                  >编辑</Button
                >
                <Popconfirm
                  :title="`确认${item.enabled ? '下架' : '上架'}「${item.name}」？`"
                  :ok-text="item.enabled ? '确认下架' : '确认上架'"
                  cancel-text="取消"
                  :disabled="
                    !editable(item) || (!item.enabled && !!serviceBlocker(item))
                  "
                  @confirm="toggle(item, 'enabled')"
                >
                  <Button
                    type="link"
                    size="small"
                    :disabled="
                      !editable(item) ||
                      (!item.enabled && !!serviceBlocker(item))
                    "
                    :loading="pending.has(item.id)"
                    >{{ item.enabled ? '下架' : '上架' }}</Button
                  >
                </Popconfirm>
              </td>
            </tr>
          </tbody>
        </table>
        <Pagination
          class="flex flex-wrap justify-end gap-y-2 pt-4"
          :current="pagination.page"
          :page-size="pagination.pageSize"
          :show-total="(total: number) => `共 ${total} 件`"
          :disabled="loading"
          :total="pagination.total"
          show-size-changer
          @change="changePage"
        />
      </Spin>
    </Card>
    <ProductServices
      v-if="serviceAccess && servicesOpen"
      :initial-bot="bot"
      @changed="reloadProducts"
      @choose="addPackage"
      @close="servicesOpen = false"
    />
    <ProductBatchPublish
      v-if="serviceAccess && publication"
      :products="publication"
      @refresh="reloadProducts"
      @cancel="publication = undefined"
    />
    <ProductEditor
      v-if="allowed && editor"
      :target="editor.target"
      :initial-service="editor.service"
      :initial-bot="
        editor.service
          ? {
              value: editor.service.bot,
              label: `${editor.service.bot_name} · #${editor.service.bot}`,
            }
          : bot
      "
      @saved="saved"
      @close="editor = undefined"
      @refresh="reloadProducts"
    />
    <Modal
      v-if="allowed && cdkHistory && auth.can('commerce.orders.read')"
      open
      :title="'商品码管理 · ' + cdkHistory.name + ' #' + cdkHistory.id"
      :width="980"
      :footer="null"
      @cancel="cdkHistory = undefined"
    >
      <p class="mb-3">
        {{ cdkHistory.bot_name }} · 机器人 #{{ cdkHistory.bot }}
      </p>
      <CdkCodeList
        :bot="cdkHistory.bot"
        :telegram-bot-id="cdkHistory.telegram_bot_id"
        :product-id="cdkHistory.id"
      />
    </Modal>
  </ManagementPage>
</template>

<style scoped>
.batch-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  align-items: center;
  padding: 0.75rem;
  margin-bottom: 0.5rem;
  background: var(--bot-raised);
  border: 1px solid var(--bot-border);
  border-radius: 0.5rem;
}
.batch-bar > span {
  margin-inline-end: auto;
}
.products {
  width: 100%;
  font-variant-numeric: tabular-nums;
  text-align: left;
  overflow-wrap: anywhere;
}

.products th,
.products td {
  padding: 0.875rem 0.75rem;
  border-bottom: 1px solid var(--bot-border);
}

.products th {
  font-size: 0.8125rem;
  font-weight: 600;
  color: var(--bot-muted);
  white-space: nowrap;
  background: var(--bot-raised);
}

.product {
  width: 26%;
}

.owner {
  width: 15%;
}

.cdk {
  width: 15%;
  white-space: nowrap;
}

.cdk :deep(.ant-btn) {
  padding-inline: 0.5rem;
}

.products :deep(.ant-tag) {
  margin: 0;
}

.actions {
  text-align: right;
  white-space: nowrap;
}

.mobile-label {
  display: none;
}

@container (width < 60rem) {
  .products,
  .products tbody {
    display: block;
  }
  .products thead {
    display: none;
  }
  .products tr {
    display: grid;
    grid-template-areas: 'product status' 'owner owner' 'kind price' 'row position' 'stock cdk' 'actions actions';
    grid-template-columns: minmax(0, 1fr) auto;
    gap: 0.5rem;
    align-items: center;
    padding-block: 1rem;
    border-bottom: 1px solid var(--bot-border);
  }
  .products tr:first-child {
    padding-top: 0;
  }
  .products td {
    width: auto;
    padding: 0;
    border: none;
  }
  .product {
    grid-area: product;
  }
  .owner {
    grid-area: owner;
    font-size: 0.8125rem;
    color: var(--bot-muted);
  }
  .kind {
    grid-area: kind;
  }
  .status {
    grid-area: status;
    text-align: right;
  }
  .cdk {
    grid-area: cdk;
    text-align: right;
  }
  .cdk :deep(.ant-switch) {
    vertical-align: middle;
  }
  .price {
    grid-area: price;
    text-align: right;
  }
  .stock {
    grid-area: stock;
  }
  .product-row {
    grid-area: row;
  }
  .product-position {
    grid-area: position;
    text-align: right;
  }
  .mobile-label {
    display: inline;
    color: var(--bot-muted);
  }
  .actions {
    grid-area: actions;
  }
  .actions :deep(.ant-btn) {
    min-width: 44px;
    min-height: 40px;
  }
}

@container (width < 32rem) {
  .filters > * {
    flex: 1;
  }
  .filters > :first-child {
    flex-basis: 100%;
  }
  .products tr {
    grid-template-areas: 'product status' 'owner owner' 'kind kind' 'price price' 'row position' 'stock cdk' 'actions actions';
  }
  .price {
    text-align: left;
  }
}
</style>
