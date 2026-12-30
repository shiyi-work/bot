<script lang="ts" setup>
import type { ModuleState } from '#/api/modules';

import {
  computed,
  onActivated,
  onBeforeUnmount,
  onMounted,
  shallowRef,
  watch,
} from 'vue';
import { RouterLink, useRouter } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';

import {
  Alert,
  Button,
  Card,
  Empty,
  Input,
  message,
  Modal,
  Spin,
  Switch,
  Tag,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  disabledAfterUpdate,
  getModulesApi,
  isCore,
  setModuleApi,
} from '#/api/modules';
import { getRuntimeStatusApi } from '#/api/runtime-status';
import { updateMenus } from '#/router/guard';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import { useLiveStatus } from '../use-live-status';
import ModuleRuntime from './module-runtime.vue';

const auth = useAuthStore();
const router = useRouter();
const items = shallowRef<ModuleState[]>([]);
const pending = shallowRef<ModuleState>();
const confirming = shallowRef(false);
const keyword = shallowRef('');
const error = shallowRef('');
const loading = shallowRef(false);
const saving = shallowRef(false);
let active = true;
const allowed = computed(() => auth.can('modules.manage'));
const canInspectRuntime = computed(
  () => allowed.value && auth.can('settings.manage'),
);
const refresh = shallowRef(0);
const runtime = useLiveStatus(
  () => canInspectRuntime.value && !error.value && refresh.value > 0,
  getRuntimeStatusApi,
  () => refresh.value,
);
const byKey = computed(() => new Map(items.value.map((m) => [m.key, m])));
let identity = 0;
let refreshAfterSave = false;

const effectiveCount = computed(
  () => items.value.filter((m) => m.effective).length,
);
const optionalCount = computed(
  () => items.value.filter((m) => !isCore(m)).length,
);
const resumingDelivery = computed(
  () =>
    !!pending.value &&
    !pending.value.enabled &&
    ['broadcasts', 'private_messages', 'private_notices', 'telegram'].includes(
      pending.value.key,
    ),
);
const affected = computed(() =>
  items.value
    .filter(
      (item) =>
        item.effective && dependencies(item).has(pending.value?.key ?? ''),
    )
    .map((item) => item.label),
);

const groups = computed(() => {
  const result = new Map<string, ModuleState[]>();
  const filter = keyword.value.trim().toLowerCase();
  for (const item of items.value) {
    if (
      !`${item.label} ${item.group} ${item.key}`.toLowerCase().includes(filter)
    )
      continue;
    const group = result.get(item.group) ?? [];
    group.push(item);
    result.set(item.group, group);
  }
  return [...result];
});

// 单发可经群发间接依赖轮询。展示完整影响范围，并指向真正需要重开的上级开关。
function dependencies(item: ModuleState) {
  const result = new Set(item.requires);
  for (const key of result) {
    for (const parent of byKey.value.get(key)?.requires ?? [])
      result.add(parent);
  }
  return result;
}

function missing(item: ModuleState) {
  return [...dependencies(item)]
    .filter((key) => !byKey.value.get(key)?.enabled)
    .map((key) => byKey.value.get(key)?.label ?? key)
    .join('、');
}

function stateLabel(item: ModuleState) {
  if (isCore(item)) return '常驻';
  if (error.value) return '当前状态未知';
  if (!item.enabled) return '已关闭';
  if (item.effective) return '模块条件已满足';
  return missing(item) ? '等待依赖' : '待核对';
}

function dependencyLabels(item: ModuleState) {
  return item.requires
    .map((key) => byKey.value.get(key)?.label ?? key)
    .join('、');
}

function actionText(item: ModuleState) {
  if (!item.enabled) return '如需恢复，请打开此模块开关。';
  const dependency = missing(item);
  if (dependency) return `请在本页开启「${dependency}」，再核对状态。`;
  return '请刷新核对模块依赖和运行设置。';
}

function apply(modules: ModuleState[]) {
  const keys = new Set(modules.map((item) => item.key));
  if (items.value.some((item) => !keys.has(item.key))) {
    throw new Error('模块状态响应不完整');
  }
  // 与旧后端短暂混用时也不展示已移除的联网开关。
  items.value = modules.filter(
    (item) => item.key !== 'telegram_account_network',
  );
  auth.setDisabledModules(disabledAfterUpdate(auth.disabledModules, modules));
  updateMenus(router);
  refresh.value++;
  error.value = '';
}

async function load() {
  if (!allowed.value || loading.value || saving.value || pending.value) return;
  const viewer = identity;
  loading.value = true;
  try {
    const result = await getModulesApi();
    if (active && viewer === identity) apply(result.modules);
  } catch (error_) {
    if (viewer !== identity) return;
    error.value = botApiErrorMessage(error_, '读取模块失败，请刷新重试。');
  } finally {
    if (viewer === identity) loading.value = false;
  }
}

function toggle(item: ModuleState) {
  if (
    !allowed.value ||
    isCore(item) ||
    loading.value ||
    saving.value ||
    pending.value ||
    error.value
  )
    return;
  pending.value = item;
  if (item.enabled || resumingDelivery.value) confirming.value = true;
  else void save();
}

async function save() {
  const target = pending.value;
  const viewer = identity;
  if (
    !allowed.value ||
    !target ||
    saving.value ||
    ((target.enabled || resumingDelivery.value) && !confirming.value)
  )
    return;
  saving.value = true;
  try {
    const result = await setModuleApi(target);
    if (!active || viewer !== identity) return;
    apply(result.modules);
    const updated = byKey.value.get(target.key);
    if (updated?.enabled && !updated.effective) {
      message.warning(
        `${target.label}的配置已保存，但当前未生效。${actionText(updated)}`,
      );
    } else {
      message.info(
        `已保存${target.label}的模块配置（版本 ${updated?.version ?? '未知'}）`,
      );
    }
  } catch (error_) {
    if (viewer !== identity) return;
    error.value =
      error_ instanceof BotApiError && error_.status === 409
        ? '模块状态已被其他管理员修改，请刷新后重新确认。'
        : botApiErrorMessage(error_, '无法确认保存结果，请刷新核对后再操作。');
  } finally {
    if (viewer === identity) {
      if (confirming.value) confirming.value = false;
      else pending.value = undefined;
      saving.value = false;
      if (refreshAfterSave) {
        refreshAfterSave = false;
        pending.value = undefined;
        if (!error.value && active) void load();
      }
    }
  }
}

watch(
  () => auth.resumeRevision,
  () => {
    if (!active || !allowed.value) return;
    if (saving.value) {
      refreshAfterSave = true;
      return;
    }
    if (pending.value)
      message.warning('页面已恢复，请核对最新模块状态后重新确认。');
    identity++;
    pending.value = undefined;
    confirming.value = false;
    loading.value = false;
    void load();
  },
);

watch(
  [allowed, () => auth.session?.user?.id],
  () => {
    identity++;
    pending.value = undefined;
    confirming.value = false;
    saving.value = false;
    refreshAfterSave = false;
    loading.value = false;
    refresh.value = 0;
    items.value = [];
    error.value = '';
    void load();
  },
  { flush: 'sync' },
);

onMounted(load);
onActivated(load);
onBeforeUnmount(() => {
  active = false;
});
</script>

<template>
  <ManagementPage title="模块管理">
    <template #description>
      <p>
        机器人编辑、启动和停止始终保留。业务模块开关影响所有账号和机器人，关闭后保留配置和历史记录。
        模块条件反映开关与依赖，实际进度以任务心跳为准。
        <template v-if="!auth.can('settings.manage')">
          当前账号无运行设置权限，请联系管理员核对。
        </template>
        <template v-else>
          任务心跳不能证明单个机器人已收到消息或连接已释放。
        </template>
      </p>
    </template>
    <div class="management-toolbar mb-4">
      <span v-if="error && items.length > 0" aria-live="polite">
        下方仅显示上次读取的配置，请刷新确认当前状态后再操作。
      </span>
      <span v-else-if="allowed && items.length > 0" aria-live="polite">
        共 {{ items.length }} 个模块，其中 {{ optionalCount }} 个可选模块，
        {{ effectiveCount }} 个满足模块条件
      </span>
      <div class="management-toolbar-actions">
        <Input
          v-model:value="keyword"
          allow-clear
          aria-label="搜索模块"
          class="management-search"
          placeholder="搜索模块或分组"
        />
        <Button
          :loading="loading"
          :disabled="!allowed || !!pending"
          @click="load"
        >
          刷新状态
        </Button>
      </div>
    </div>

    <Alert
      v-if="!allowed"
      show-icon
      type="error"
      message="当前账号无模块管理权限，请联系管理员核对。"
    />
    <Alert
      v-else-if="error"
      class="mb-4"
      show-icon
      type="error"
      :message="error"
    />
    <Spin :spinning="loading">
      <div class="grid gap-4">
        <Card v-for="[group, rows] in groups" :key="group" :title="group">
          <section v-for="item in rows" :key="item.key" class="module-row">
            <div>
              <h3 class="module-label">
                {{ item.label }}
                <Tag :color="item.effective && !error ? 'blue' : 'warning'">
                  {{ stateLabel(item) }}
                </Tag>
              </h3>
              <p>{{ item.description }}</p>
              <p
                v-if="isCore(item) && typeof item.legacy_enabled === 'boolean'"
              >
                旧开关记录为{{ item.legacy_enabled ? '开启' : '关闭' }}（版本
                {{ item.version }}），仅供核对。
              </p>
              <p v-if="!isCore(item)">
                {{ error ? '上次配置' : '配置'
                }}{{ item.enabled ? '开启' : '关闭' }} · 版本
                {{ item.version }} · 依赖{{ dependencyLabels(item) || '无' }}
              </p>
              <p
                v-if="
                  !error &&
                  !isCore(item) &&
                  !item.effective &&
                  (item.blocking_reason || actionText(item))
                "
                class="module-blocking"
              >
                <template v-if="item.blocking_reason">
                  {{ item.blocking_reason.message }}（{{
                    item.blocking_reason.code
                  }}）
                </template>
                {{ actionText(item) }}
              </p>
              <ModuleRuntime
                v-if="!error && canInspectRuntime && !isCore(item)"
                :item="item"
                :runtime="runtime"
              />
              <RouterLink
                v-if="item.key === 'telegram' && auth.can('bots.read')"
                to="/admin/telegram-bots"
              >
                在机器人管理核对每台机器人的启停和轮询状态
              </RouterLink>
              <template
                v-if="!error && item.key === 'lightsail' && item.effective"
              >
                <RouterLink
                  v-if="auth.can('lightsail.manage')"
                  to="/admin/lightsail"
                >
                  管理 AWS 账号和服务器
                </RouterLink>
                <RouterLink
                  v-else-if="auth.session?.local_access"
                  :to="{
                    path: LOGIN_PATH,
                    query: { redirect: '/admin/lightsail' },
                  }"
                >
                  登录员工超级管理员账号以管理光帆
                </RouterLink>
              </template>
            </div>
            <Switch
              v-if="!isCore(item)"
              :aria-label="item.label"
              :checked="item.enabled"
              checked-children="开"
              :disabled="loading || !!pending || !!error"
              :loading="saving && pending?.key === item.key"
              un-checked-children="关"
              @change="toggle(item)"
            />
          </section>
        </Card>
        <Empty
          v-if="allowed && !loading && !error && groups.length === 0"
          description="未找到匹配的模块"
        />
      </div>
    </Spin>
    <Modal
      v-if="pending"
      :open="confirming"
      :after-close="() => (pending = undefined)"
      :title="`${resumingDelivery ? '开启' : '关闭'}「${pending?.label}」？`"
      :confirm-loading="saving"
      :ok-text="resumingDelivery ? '确认开启' : '确认关闭'"
      ok-type="danger"
      cancel-text="取消"
      :closable="!saving"
      :cancel-button-props="{ disabled: saving }"
      :mask-closable="false"
      @cancel="!saving && (confirming = false)"
      @ok="save"
    >
      <p>{{ pending?.description }}</p>
      <template v-if="resumingDelivery">
        <p>
          启用后可能立即投递积压消息。普通群发可在「消息群发」里先取消，再恢复投递。
          如需核对单人私聊，请在维护期间保留 Web
          服务，停止投递并防止监督器自动重启，再启用相关模块核对和取消过时的单发任务。
        </p>
        <p v-if="runtime">
          最近读取的全系统单发与群发待发合计
          {{ runtime.pending_messages }} 条，数量可能变化。
        </p>
        <p v-else>当前无法确认待发数量，请联系具名员工超级管理员核对。</p>
      </template>
      <p v-else-if="affected.length > 0">
        同时暂停{{ affected.join('、') }}，保留各自的开关设置。
      </p>
      <p v-if="!resumingDelivery">已发出的请求或正在处理的批次可能继续完成。</p>
      <Alert
        v-if="pending && ['commerce', 'recharge', 'tron'].includes(pending.key)"
        type="warning"
        show-icon
        message="请先核对待到账订单。暂停期间可能漏单，恢复后需人工核对链上记录。"
      />
    </Modal>
  </ManagementPage>
</template>

<style scoped>
.module-row {
  display: flex;
  gap: 1rem;
  align-items: center;
  justify-content: space-between;
  padding-block: 1rem;
}

.module-row:first-child {
  padding-top: 0;
}

.module-row:last-child {
  padding-bottom: 0;
}

.module-row + .module-row {
  border-top: 1px solid var(--management-divider);
}

.module-label {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  align-items: center;
  margin: 0;
  font-size: 1rem;
  font-weight: 600;
}

.module-row p {
  margin: 0.25rem 0 0;
  line-height: 1.6;
  color: var(--management-secondary);
}

.module-row .module-blocking {
  color: var(--ant-color-warning-text, var(--management-secondary));
  overflow-wrap: anywhere;
}

.module-row > div {
  min-width: 0;
}

.module-row :deep(.ant-switch) {
  flex-shrink: 0;
}

.module-row a {
  display: inline-block;
  margin-top: 0.5rem;
  color: var(--management-focus);
}
</style>
