<script setup lang="ts">
import type { CommerceCurrency } from '#/api/commerce';
import type { BalanceChange, BalanceOwner } from '#/api/commerce-balances';
import type { TelegramUser } from '#/api/telegram-directory';

import { computed, onBeforeUnmount, shallowRef } from 'vue';

import {
  Alert,
  Button,
  Input,
  message,
  Modal,
  RadioGroup,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { adjustBalanceApi } from '#/api/commerce-balances';

import { isCommerceAmount } from './commerce-amount';
import { createRequestId } from './commerce-request-id';

const props = defineProps<{ owner: BalanceOwner; user: TelegramUser }>();
const emit = defineEmits<{ close: []; reload: [] }>();
const currency = shallowRef<CommerceCurrency>('TRX');
const target = shallowRef('');
const reason = shallowRef('');
const change = shallowRef<BalanceChange>();
const saving = shallowRef(false);
const error = shallowRef('');
const outcome = shallowRef<'stale' | 'uncertain'>();
let active = true;
onBeforeUnmount(() => {
  active = false;
});

const current = computed(() =>
  currency.value === 'TRX' ? props.user.trx_balance : props.user.usdt_balance,
);
const frozen = computed(() =>
  currency.value === 'TRX' ? props.user.trx_frozen : props.user.usdt_frozen,
);
const available = computed(() =>
  currency.value === 'TRX'
    ? props.user.trx_available
    : props.user.usdt_available,
);

// 全程按最小单位计算差额，避免大额余额在二次确认时丢失末位。
function units(amount: string) {
  const [whole, fraction = ''] = amount.split('.');
  return BigInt(whole + fraction.padEnd(6, '0'));
}

function formatUnits(amount: bigint) {
  const digits = amount.toString().padStart(7, '0');
  const fraction = digits.slice(-6).replace(/0+$/, '');
  return digits.slice(0, -6) + (fraction ? '.' + fraction : '');
}

const difference = computed(() => {
  if (!current.value || !isCommerceAmount(target.value.trim(), true)) return '';
  const delta = units(target.value.trim()) - units(current.value);
  if (!delta) return '0';
  return delta < 0 ? `-${formatUnits(-delta)}` : `+${formatUnits(delta)}`;
});

const targetAvailable = computed(() =>
  change.value && frozen.value
    ? formatUnits(units(change.value.target_balance) - units(frozen.value))
    : undefined,
);

const validation = computed(() => {
  if (!difference.value || !current.value)
    return '请输入非负金额，最多六位小数，最高为 9223372036854.775807。';
  // 旧版服务同时省略两个字段；新版数据不完整或不一致时不能确认调账。
  if (frozen.value !== undefined || available.value !== undefined) {
    if (
      !frozen.value ||
      !available.value ||
      !isCommerceAmount(frozen.value, true) ||
      !isCommerceAmount(available.value, true) ||
      units(current.value) !== units(frozen.value) + units(available.value)
    )
      return '余额信息不完整或不一致，请刷新列表后重新核对。';
    if (units(target.value.trim()) < units(frozen.value))
      return '目标账面余额不能低于冻结金额。';
  }
  if (difference.value === '0') return '目标余额与当前余额相同。';
  const text = reason.value.trim();
  if (!text || text.length > 200 || /[\r\n]/.test(text))
    return '请填写调整原因，最多 200 字。';
  return '';
});

function preview() {
  if (
    !active ||
    validation.value ||
    change.value ||
    !current.value ||
    !props.user.balance_version
  )
    return;
  error.value = '';
  change.value = {
    ...props.owner,
    currency: currency.value,
    balance_version: props.user.balance_version,
    expected_balance: current.value,
    request_id: createRequestId(),
    target_balance: target.value.trim(),
    reason: reason.value.trim(),
  };
}

function close() {
  if (saving.value) return;
  if (outcome.value) emit('reload');
  else emit('close');
}

async function save() {
  const request = change.value;
  if (!active || !request || saving.value || outcome.value === 'stale') return;
  saving.value = true;
  error.value = '';
  try {
    const result = await adjustBalanceApi(request);
    if (!active) return;
    if (
      !isCommerceAmount(result.balance_before, true) ||
      !isCommerceAmount(result.balance_after, true) ||
      units(result.balance_before) !== units(request.expected_balance) ||
      units(result.balance_after) !== units(request.target_balance)
    ) {
      throw new Error('调账后的余额与请求不符');
    }
    message.success(`调账已完成，单号 ${result.public_id}`);
    emit('reload');
  } catch (cause) {
    if (!active) return;
    const status = cause instanceof BotApiError ? cause.status : undefined;
    if (status === 400 && !outcome.value) {
      change.value = undefined;
      error.value = botApiErrorMessage(cause, '请检查金额和调整原因。');
    } else if (status && [401, 403, 404, 409].includes(status)) {
      outcome.value = 'stale';
      error.value =
        status === 409
          ? '余额或账户信息已变化，请刷新列表后重新核对。'
          : '账户或权限已变化，请刷新列表。';
    } else {
      // 首次写入可能已提交。锁定原请求编号和全部字段，防止重试生成第二张调账单。
      outcome.value = 'uncertain';
      error.value =
        '未能确认调账结果。请重试原请求，或刷新列表后查看调账记录。';
    }
  } finally {
    saving.value = false;
  }
}
</script>

<template>
  <Modal
    open
    :title="change ? '确认余额调整' : '编辑余额'"
    :closable="!saving"
    :keyboard="!saving"
    :mask-closable="false"
    @cancel="close"
  >
    <div class="my-4 grid gap-1 break-all">
      <strong>{{ user.bot_name }} · #{{ owner.bot }}</strong>
      <span class="text-muted-foreground"
        >机器人 ID {{ owner.telegram_bot_id }}</span
      >
      <span
        >用户 ID {{ owner.telegram_user_id }}
        {{ user.username ? `· @${user.username}` : '' }}</span
      >
    </div>
    <Alert v-if="error" show-icon type="error" :message="error" class="mb-4" />
    <template v-if="change">
      <Alert
        v-if="!error"
        show-icon
        type="warning"
        message="确认后立即调整商城余额，并生成调账单和流水。"
      />
      <dl class="my-4 grid grid-cols-[auto_1fr] gap-3 tabular-nums">
        <dt>当前账面余额</dt>
        <dd class="text-right">
          {{ change.expected_balance }} {{ change.currency }}
        </dd>
        <dt>目标账面余额</dt>
        <dd class="text-right">
          {{ change.target_balance }} {{ change.currency }}
        </dd>
        <template v-if="frozen">
          <dt>冻结金额</dt>
          <dd class="text-right">{{ frozen }} {{ change.currency }}</dd>
          <dt>调整后可用</dt>
          <dd class="text-right">
            {{ targetAvailable }} {{ change.currency }}
          </dd>
        </template>
        <dt>调整金额</dt>
        <dd class="text-right font-semibold">
          {{ difference }} {{ change.currency }}
        </dd>
        <dt>调整原因</dt>
        <dd class="break-all text-right">{{ change.reason }}</dd>
      </dl>
    </template>
    <div v-else class="grid gap-2">
      <RadioGroup
        v-model:value="currency"
        aria-label="币种"
        :options="['TRX', 'USDT']"
        @change="target = ''"
      />
      <p class="text-muted-foreground tabular-nums">
        当前账面余额 {{ current }} {{ currency }}
        <br />
        冻结 {{ frozen ?? '—' }} {{ currency }} · 可用 {{ available ?? '—' }}
        {{ currency }}
      </p>
      <label for="target-balance">目标账面余额</label>
      <Input
        id="target-balance"
        v-model:value="target"
        aria-label="目标余额"
        inputmode="decimal"
        autocomplete="off"
        :suffix="currency"
        placeholder="填写调整后的余额，最多六位小数"
      />
      <label class="mt-2" for="balance-reason">调整原因</label>
      <Input
        id="balance-reason"
        v-model:value="reason"
        aria-label="调整原因"
        :maxlength="200"
        placeholder="必填，将记入调账单"
      />
      <span
        v-if="validation && target"
        role="alert"
        class="text-destructive text-sm"
        >{{ validation }}</span
      >
    </div>
    <template #footer>
      <template v-if="outcome">
        <Button :disabled="saving" @click="close">刷新列表</Button>
        <Button
          v-if="outcome === 'uncertain'"
          type="primary"
          :loading="saving"
          @click="save"
        >
          重试原请求
        </Button>
      </template>
      <template v-else-if="change">
        <Button :disabled="saving" @click="change = undefined">返回修改</Button>
        <Button type="primary" :loading="saving" @click="save">确认调账</Button>
      </template>
      <template v-else>
        <Button @click="close">取消</Button>
        <Button type="primary" :disabled="!!validation" @click="preview"
          >核对调整</Button
        >
      </template>
    </template>
  </Modal>
</template>
