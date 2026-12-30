<script setup lang="ts">
import type { RechargeAddress, RechargeBot } from '#/api/commerce-recharges';

import { computed, onBeforeUnmount, onMounted, shallowRef } from 'vue';

import { Alert, Button, Input, Modal, Spin, Switch, Tag } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  getRechargeAddressApi,
  saveRechargeAddressApi,
} from '#/api/commerce-recharges';
import { useAuthStore } from '#/store';

import TaskReadiness from '../components/task-readiness.vue';

const props = defineProps<{
  bot: RechargeBot;
  disabled?: boolean;
  inEditor?: boolean;
}>();
const emit = defineEmits<{ reload: [] }>();
const auth = useAuthStore();
const current = shallowRef<RechargeAddress>();
const loading = shallowRef(false);
const loadError = shallowRef('');
const lifetime = new AbortController();
const open = shallowRef(false);
const address = shallowRef('');
const enabled = shallowRef(false);
const saving = shallowRef(false);
const saveError = shallowRef('');
const confirming = shallowRef(false);
const changed = computed(
  () =>
    current.value?.address !== address.value.trim() ||
    current.value?.enabled !== enabled.value,
);
const valid = computed(() =>
  /^T[1-9A-HJ-NP-Za-km-z]{33}$/.test(address.value.trim()),
);

function matchesBot(config: RechargeAddress) {
  return (
    config.bot === props.bot.id &&
    config.telegram_bot_id === props.bot.telegram_bot_id
  );
}

async function load() {
  if (!props.bot.telegram_bot_id || loading.value || props.disabled) return;
  loadError.value = '';
  loading.value = true;
  try {
    const response = await getRechargeAddressApi(props.bot.id, lifetime.signal);
    if (lifetime.signal.aborted) return;
    if (!matchesBot(response)) {
      loadError.value = '机器人身份已变化，请重新加载。';
      return;
    }
    current.value = response;
    if (props.inEditor && !props.disabled) edit();
  } catch (error) {
    if (!lifetime.signal.aborted)
      loadError.value = botApiErrorMessage(error, '收款配置加载失败。');
  } finally {
    loading.value = false;
  }
}

function edit() {
  if (!current.value?.telegram_bot_id) return;
  address.value = current.value.address;
  enabled.value = current.value.address ? current.value.enabled : true;
  confirming.value = false;
  saveError.value = '';
  open.value = true;
}

async function save() {
  const previous = current.value;
  if (
    !previous?.telegram_bot_id ||
    !auth.can('commerce.orders') ||
    !confirming.value ||
    saving.value ||
    !changed.value ||
    !valid.value
  )
    return;
  saving.value = true;
  const next = { address: address.value.trim(), enabled: enabled.value };
  try {
    const result = await saveRechargeAddressApi(previous, next);
    if (lifetime.signal.aborted) return;
    if (
      !matchesBot(result) ||
      result.address !== next.address ||
      result.enabled !== next.enabled
    ) {
      throw new Error('收款配置响应与提交内容不一致');
    }
    current.value = result;
    open.value = false;
  } catch (error) {
    if (lifetime.signal.aborted) return;
    if (error instanceof BotApiError && error.status === 400) {
      saveError.value = botApiErrorMessage(error, '请检查收款地址。');
      confirming.value = false;
      return;
    }
    // 超时或并发修改时，以重新读取的目标身份和地址为准，不能用原表单再次覆盖。
    open.value = false;
    current.value = undefined;
    loadError.value = botApiErrorMessage(
      error,
      '未能确认保存结果，请重新加载。',
    );
  } finally {
    saving.value = false;
  }
}

onMounted(() => {
  if (!props.inEditor) void load();
});
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <div class="management-toolbar-actions">
    <template v-if="inEditor">
      <Button
        :disabled="disabled || !bot.telegram_bot_id"
        :loading="loading"
        @click="load"
      >
        充值设置
      </Button>
      <span v-if="!bot.telegram_bot_id" class="text-muted-foreground text-sm">
        请先绑定 Telegram 机器人身份。
      </span>
      <span v-else-if="loadError" class="text-destructive text-sm" role="alert">
        {{ loadError }}
      </span>
    </template>
    <span v-else-if="!bot.telegram_bot_id" class="text-muted-foreground">
      请先绑定 Telegram 机器人身份。
    </span>
    <Spin v-else-if="loading" size="small" />
    <template v-else-if="loadError">
      <span role="alert">{{ loadError }}</span>
      <Button @click="emit('reload')">重新加载</Button>
    </template>
    <template v-else-if="current">
      <Tag :color="current.enabled ? 'success' : 'default'">
        {{
          current.enabled
            ? '收款地址已启用'
            : current.address
              ? '收款已停用'
              : '未配置收款地址'
        }}
      </Tag>
      <code v-if="current.address" class="break-all">{{
        current.address
      }}</code>
      <Button @click="edit">收款设置</Button>
    </template>

    <Modal
      v-if="open && current"
      open
      :title="inEditor ? '充值设置' : '收款设置'"
      :closable="!saving"
      :keyboard="!saving"
      :mask-closable="false"
      @cancel="open = false"
    >
      <p class="mb-3 mt-4 break-all font-medium">
        {{ bot.name }} · #{{ bot.id }} · Telegram ID
        {{ current.telegram_bot_id }}
      </p>
      <TaskReadiness v-if="inEditor" class="mb-3" service="recharge" />
      <template v-if="confirming">
        <Alert
          show-icon
          type="warning"
          message="请核对本次收款设置"
          description="设置仅影响新充值单。已创建的订单仍使用下单时的收款地址和有效期。"
        />
        <div class="my-4 break-all">
          <div v-if="current.address" class="text-muted-foreground">
            原地址 {{ current.address }}
          </div>
          <strong>{{ enabled ? '启用' : '停用' }}收款</strong>
          <code class="mt-1 block">{{ address.trim() }}</code>
        </div>
      </template>
      <template v-else>
        <Alert
          class="mb-4"
          show-icon
          type="info"
          message="可先保存收款地址。仅在扫块与到账核验服务就绪后才接受新的链上充值单。"
        />
        <Alert
          v-if="saveError"
          class="mb-4"
          show-icon
          type="error"
          :message="saveError"
        />
        <label for="recharge-address">TRON 主网收款地址</label>
        <Input
          id="recharge-address"
          v-model:value="address"
          aria-label="TRON 主网收款地址"
          class="mb-1 mt-2"
          autocomplete="off"
          placeholder="以 T 开头的 34 位地址"
          @input="saveError = ''"
        />
        <p v-if="address && !valid" role="alert" class="text-destructive">
          请输入以 T 开头的 34 位 TRON 地址。
        </p>
        <p v-else class="text-muted-foreground">
          用于接收 TRX 和 TRC20 USDT。只填写公开地址。
        </p>
        <div class="mt-5 flex items-center gap-2">
          <Switch v-model:checked="enabled" aria-label="启用收款" />启用收款
        </div>
      </template>
      <template #footer>
        <template v-if="confirming">
          <Button :disabled="saving" @click="confirming = false">
            返回修改
          </Button>
          <Button type="primary" :loading="saving" @click="save">
            确认保存
          </Button>
        </template>
        <template v-else>
          <Button @click="open = false">取消</Button>
          <Button
            type="primary"
            :disabled="!changed || !valid"
            @click="confirming = true"
          >
            核对设置
          </Button>
        </template>
      </template>
    </Modal>
  </div>
</template>
