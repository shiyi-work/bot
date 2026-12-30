<script setup lang="ts">
import type { FreezeSettings } from '#/api/tron-freeze';

import { computed, onBeforeUnmount, onMounted, shallowRef } from 'vue';

import {
  Alert,
  Button,
  Card,
  message,
  Select,
  Switch,
  Tag,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  createFreezeBroadcastApi,
  deleteFreezeBroadcastApi,
  getFreezeSettingsApi,
  saveFreezeSourcesApi,
} from '#/api/tron-freeze';
import { useAuthStore } from '#/store';

import FreezeBroadcasts from './freeze-broadcasts.vue';

const auth = useAuthStore();
const canInspectRuntime = computed(
  () => auth.can('modules.manage') && auth.can('settings.manage'),
);
const canConfigureNode = computed(() => {
  const session = auth.session;
  return (
    session?.authenticated &&
    session.can_manage_network_options &&
    session.user?.id &&
    auth.can('settings.manage')
  );
});
const lifetime = new AbortController();
const data = shallowRef<FreezeSettings>();
const pending = shallowRef(false);
const account = shallowRef<null | number>(null);
const busy = shallowRef(false);
const stale = shallowRef(false);
const error = shallowRef('');
const locked = computed(() => busy.value || stale.value);
const dirty = computed(
  () =>
    data.value &&
    (pending.value !== data.value.pending_enabled ||
      account.value !== data.value.sentinel_account),
);
const missingAccount = computed(
  () =>
    account.value !== null &&
    !data.value?.accounts.some((item) => item.id === account.value),
);
const accountOptions = computed(() => [
  { label: '关闭群消息采集', value: 0 },
  ...(missingAccount.value && account.value !== null
    ? [{ label: '账号不可用', value: account.value, disabled: true }]
    : []),
  ...(data.value?.accounts.map((item) => ({
    label: item.name,
    value: item.id,
  })) ?? []),
]);

function allowed() {
  return (
    !lifetime.signal.aborted &&
    auth.can('settings.manage') &&
    auth.moduleEnabled('tron')
  );
}

async function update(action: () => Promise<FreezeSettings>, success?: string) {
  if (!allowed() || busy.value || (success && stale.value)) return;
  busy.value = true;
  error.value = '';
  try {
    const result = await action();
    if (!allowed()) return;
    data.value = result;
    stale.value = false;
    pending.value = result.pending_enabled;
    account.value = result.sentinel_account;
    if (success) message.success(success);
  } catch (error_) {
    if (!allowed()) return;
    if (error_ instanceof BotApiError && error_.status === 409) {
      stale.value = true;
      error.value = '设置、群组或账号已变更，请重新加载后再操作。';
    } else {
      error.value = botApiErrorMessage(
        error_,
        success ? '保存失败，请检查配置后重试。' : '无法加载冻结预警设置。',
      );
    }
  } finally {
    busy.value = false;
  }
}

function reload() {
  return update(() => getFreezeSettingsApi(lifetime.signal));
}

function save() {
  const current = data.value;
  if (!current || !dirty.value || missingAccount.value) return;
  const payload = {
    pending_enabled: pending.value,
    sentinel_account: account.value,
    version: current.version,
  };
  return update(() => saveFreezeSourcesApi(payload), '预警来源已保存');
}

function cancel() {
  if (locked.value || !data.value) return;
  pending.value = data.value.pending_enabled;
  account.value = data.value.sentinel_account;
}

onMounted(reload);
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <div class="freeze-settings">
    <Alert v-if="error" type="error" :message="error" show-icon role="alert">
      <template #action>
        <Button :loading="busy" size="small" @click="reload">重新加载</Button>
      </template>
    </Alert>
    <Card v-if="data || busy" :loading="!data" title="预警来源">
      <template #extra>
        <Button :disabled="dirty || busy || stale" @click="reload">
          刷新设置
        </Button>
      </template>
      <template v-if="data">
        <p class="hint">
          原有链上提案和执行通知继续生效。以下两种来源只能提供风险提示，无法保证提前量。
        </p>
        <div class="source">
          <div>
            <div class="management-toolbar-actions">
              <strong>待打包交易池</strong>
              <Tag :color="data.pending_available ? 'success' : 'warning'">
                {{
                  data.pending_available
                    ? '网络和节点已配置'
                    : '请检查网络或节点'
                }}
              </Tag>
            </div>
            <p class="hint">监听专用 FullNode 中尚未打包的 USDT 冻结调用。</p>
            <p v-if="!data.pending_available" class="hint">
              {{
                canConfigureNode ? '请在运行设置中' : '请联系管理员'
              }}配置交易池节点。 HTTPS 节点还需添加到允许访问的主机名单。
            </p>
          </div>
          <Switch
            v-model:checked="pending"
            aria-label="待打包交易池监控"
            checked-children="开启"
            un-checked-children="关闭"
            :disabled="locked"
          />
        </div>
        <div class="source">
          <div>
            <div class="management-toolbar-actions">
              <strong>TRONSentinel 群消息</strong>
              <Tag :color="data.sentinel_available ? 'success' : 'warning'">
                {{
                  data.sentinel_available ? '账号模块已开启' : '账号模块不可用'
                }}
              </Tag>
            </div>
            <p class="hint">
              选择已登录的 Telegram 个人账号，只读采集指定机器人的新提醒。已用于
              Bark 私聊提醒的账号不可选。
            </p>
            <p v-if="!data.sentinel_available" class="hint">
              {{
                auth.can('modules.manage') ? '请在模块管理中' : '请联系管理员'
              }}启用 Telegram 账号。
            </p>
            <p v-if="missingAccount" role="alert" class="text-destructive">
              当前账号已不可用，请重新选择或关闭采集。
            </p>
            <p
              v-else-if="data.accounts.length === 0 && data.sentinel_available"
              class="hint"
            >
              {{
                auth.can('accounts.manage') && auth.moduleEnabled('accounts')
                  ? '暂无可用账号，请先在「Telegram 账号」中登录。'
                  : '暂无可用账号，请联系管理员登录 Telegram 账号。'
              }}
            </p>
          </div>
          <Select
            :value="account ?? 0"
            :options="accountOptions"
            :disabled="locked"
            aria-label="TRONSentinel 采集账号"
            class="account-select"
            @update:value="account = $event ? Number($event) : null"
          />
        </div>
        <div class="management-toolbar">
          <div class="hint">
            可提前保存配置。{{
              canInspectRuntime ? '请在模块管理中' : '请联系管理员'
            }}核对冻结预警采集进程的运行状态。
          </div>
          <div class="management-toolbar-actions">
            <Button v-if="dirty" :disabled="locked" @click="cancel">
              取消修改
            </Button>
            <Button
              :disabled="!dirty || locked || missingAccount"
              :loading="busy && dirty"
              type="primary"
              @click="save"
            >
              保存预警来源
            </Button>
          </div>
        </div>
      </template>
    </Card>
    <FreezeBroadcasts
      v-if="data"
      :key="data.version"
      :can-inspect-runtime="canInspectRuntime"
      :settings="data"
      :disabled="locked || !!dirty"
      :dirty="!!dirty"
      @add="
        (payload) =>
          !dirty &&
          update(() => createFreezeBroadcastApi(payload), '群播绑定已添加')
      "
      @remove="
        (id) =>
          !dirty && update(() => deleteFreezeBroadcastApi(id), '群播绑定已移除')
      "
    />
  </div>
</template>

<style scoped>
.freeze-settings {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 1rem;
}

.source {
  display: flex;
  gap: 1rem;
  align-items: center;
  justify-content: space-between;
  padding-block: 1.25rem;
  border-block-end: 1px solid var(--management-divider);
}

.hint {
  margin: 0;
  font-size: 0.8125rem;
  line-height: 1.75;
  color: var(--management-secondary);
  overflow-wrap: anywhere;
}

.source .hint {
  margin-top: 0.375rem;
}

.source + .management-toolbar {
  margin-top: 1.25rem;
}

.account-select {
  flex-shrink: 0;
  width: 15rem;
  max-width: 100%;
}

@container (max-width: 42rem) {
  .source {
    flex-direction: column;
    align-items: flex-start;
  }

  .account-select {
    width: 100%;
  }
}
</style>
