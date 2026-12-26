<script setup lang="ts">
import type {
  CaseResolution,
  SubscriptionCase,
  SubscriptionCaseDetail,
} from '#/api/commerce-subscription-cases';

import { computed, onBeforeUnmount, onMounted, shallowRef } from 'vue';

import {
  Alert,
  Button,
  Checkbox,
  Input,
  Modal,
  Spin,
  Textarea,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  getSubscriptionCaseApi,
  resolveSubscriptionCaseApi,
} from '#/api/commerce-subscription-cases';

import { isCommerceAmount } from './commerce-amount';
import { caseTimeUtc, formatCaseTime } from './subscription-case-time';
import { useSubscriptionOperator } from './use-subscription-operator';

const props = defineProps<{ target: SubscriptionCase }>();
const emit = defineEmits<{ close: []; updated: [] }>();
const operator = useSubscriptionOperator('cases');
const originalUser = operator.value;
const lifetime = new AbortController();
const detail = shallowRef<SubscriptionCaseDetail>();
const reason = shallowRef('');
const evidence = shallowRef('');
const effective = shallowRef('');
const staged = shallowRef<CaseResolution>();
const verified = shallowRef(false);
const loading = shallowRef(false);
const saving = shallowRef(false);
const error = shallowRef('');
const busy = computed(() => loading.value || saving.value);
const eligible = computed(() =>
  Boolean(originalUser && operator.value === originalUser),
);
const eventNames: Record<string, string> = {
  reserve: '冻结款项',
  manual: '转人工',
  late_success: '迟到回执 · 已开通',
  late_failure: '迟到回执 · 未开通',
  settle: '结算',
  release: '解冻',
};

function matches(record: SubscriptionCase) {
  const target = props.target;
  return (
    record.operation_id === target.operation_id &&
    record.bot === target.bot &&
    record.currency === target.currency &&
    record.amount === target.amount &&
    isCommerceAmount(record.amount) &&
    record.quantity === target.quantity
  );
}

function resetChoice() {
  staged.value = undefined;
  verified.value = false;
}

async function read() {
  if (!eligible.value || busy.value) return;
  resetChoice();
  error.value = '';
  detail.value = undefined;
  reason.value = '';
  evidence.value = '';
  effective.value = '';
  loading.value = true;
  try {
    const result = await getSubscriptionCaseApi(
      props.target.operation_id,
      lifetime.signal,
    );
    if (!eligible.value || lifetime.signal.aborted) return;
    if (
      !matches(result) ||
      !['manual', 'settled', 'released'].includes(result.status)
    ) {
      error.value = '订单、机器人或冻结信息不符，请关闭详情并刷新列表。';
      return;
    }
    detail.value = result;
    if (
      result.version !== props.target.version ||
      result.status !== props.target.status
    )
      emit('updated');
  } catch (cause) {
    if (!lifetime.signal.aborted)
      error.value = botApiErrorMessage(cause, '无法核对订单详情，请重新读取。');
  } finally {
    loading.value = false;
  }
}

function stage(decision: CaseResolution['decision']) {
  const row = detail.value;
  if (
    !eligible.value ||
    !row ||
    row.status !== 'manual' ||
    busy.value ||
    staged.value
  )
    return;
  const material = {
    reason: reason.value.trim(),
    evidence: evidence.value.trim(),
    version: row.version,
    confirmed: true as const,
  };
  if (
    !material.reason ||
    !material.evidence ||
    material.reason.length > 500 ||
    material.evidence.length > 500
  ) {
    error.value = '请填写处理原因和脱敏核实依据，每项 1 至 500 字。';
    return;
  }
  error.value = '';
  if (decision === 'settle') {
    const timestamp = caseTimeUtc(effective.value, '+08:00');
    const created = caseTimeUtc(row.order_created_at);
    const frozen = caseTimeUtc(row.created_at);
    if (
      !timestamp ||
      !created ||
      !frozen ||
      timestamp < created ||
      timestamp < frozen ||
      timestamp > new Date().toISOString().replace('Z', '999Z')
    ) {
      error.value =
        '请填写准确的开通时间，不能早于下单时间或冻结时间，也不能晚于当前时间。';
      return;
    }
    staged.value = {
      ...material,
      decision,
      effective_at: timestamp,
    };
  } else {
    staged.value = { ...material, decision };
  }
}

async function submit() {
  const choice = staged.value;
  const order = detail.value;
  if (
    !eligible.value ||
    !verified.value ||
    !order ||
    order.status !== 'manual' ||
    !choice ||
    choice.version !== order.version ||
    busy.value
  )
    return;
  saving.value = true;
  error.value = '';
  try {
    const result = await resolveSubscriptionCaseApi(order.operation_id, choice);
    if (!eligible.value || lifetime.signal.aborted) return;
    if (
      !matches(result) ||
      (choice.decision === 'settle'
        ? result.status !== 'settled' ||
          !result.effective_at ||
          caseTimeUtc(result.effective_at) !== choice.effective_at
        : result.status !== 'released' || result.effective_at !== null)
    ) {
      throw new Error('处理回执与原订单不符');
    }
    detail.value = result;
    emit('updated');
  } catch (cause) {
    if (!eligible.value || lifetime.signal.aborted) return;
    const status = cause instanceof BotApiError ? cause.status : undefined;
    if (status === 400) {
      error.value = botApiErrorMessage(cause, '请核对原因、证据和开通时间。');
    } else {
      // 版本冲突或回执丢失时禁止重发旧决定。重新读取后才能重新核实。
      detail.value = undefined;
      error.value =
        status === 409
          ? '订单状态已变化，请重新读取处理结果。'
          : status === 401 || status === 403
            ? '当前登录或资金处理权限已失效。'
            : status === 404
              ? '未找到此待办，请刷新订单列表。'
              : '未能确认处理结果，请重新读取原订单，切勿重复提交。';
      emit('updated');
    }
  } finally {
    resetChoice();
    saving.value = false;
  }
}

onMounted(read);
onBeforeUnmount(() => lifetime.abort());
</script>

<template>
  <Modal
    v-if="eligible"
    open
    :width="660"
    :title="staged ? '确认资金处理' : '订阅异常详情'"
    :closable="!saving"
    :keyboard="!saving"
    :mask-closable="false"
    @cancel="emit('close')"
  >
    <Alert v-if="error" class="mb-3" type="error" show-icon :message="error" />
    <Spin v-if="loading" class="block py-8" />
    <div v-else-if="detail" class="grid gap-3 break-words">
      <dl class="facts">
        <dt>订单号</dt>
        <dd>{{ detail.operation_id }}</dd>
        <dt>业务机器人</dt>
        <dd>{{ detail.bot_name }} · #{{ detail.bot }}</dd>
        <dt>订阅服务</dt>
        <dd>
          {{ detail.service_name }} · {{ detail.product_name }} ×
          {{ detail.quantity }}
        </dd>
        <dt>原冻结金额</dt>
        <dd>
          <strong>{{ detail.amount }} {{ detail.currency }}</strong>
        </dd>
        <dt>下单时间</dt>
        <dd>{{ formatCaseTime(detail.order_created_at) }}</dd>
        <dt>冻结时间</dt>
        <dd>{{ formatCaseTime(detail.created_at) }}</dd>
        <dt>自动核实截止</dt>
        <dd>{{ formatCaseTime(detail.deadline) }}</dd>
        <dt>转人工时间</dt>
        <dd>
          {{ detail.manual_at ? formatCaseTime(detail.manual_at) : '—' }}
        </dd>
      </dl>
      <Alert
        v-if="detail.late_result"
        show-icon
        type="warning"
        :message="`收到迟到回执（${detail.late_result === 'success' ? '已开通' : '未开通'}）。请核对下方记录，回执不会自动改变款项状态。`"
      />
      <details v-if="detail.events.length">
        <summary class="cursor-pointer">
          核实记录（{{ detail.events.length }}）
        </summary>
        <div v-for="event in detail.events" :key="event.version" class="my-2">
          <strong>{{ eventNames[event.kind] ?? '订单变更' }}</strong> ·
          {{ formatCaseTime(event.created_at) }}
          <span v-if="event.operator_id"> · 员工 #{{ event.operator_id }}</span>
          <p v-if="event.effective_at">
            开通时间 {{ formatCaseTime(event.effective_at) }}
          </p>
          <p v-if="event.reason">{{ event.reason }}</p>
          <p v-if="event.evidence">{{ event.evidence }}</p>
        </div>
      </details>
      <template v-if="detail.status !== 'manual'">
        <Alert
          type="success"
          show-icon
          :message="
            detail.status === 'settled'
              ? '已结算原冻结款'
              : '已解冻并释放预留库存'
          "
        />
        <dl class="facts">
          <dt>处理员工</dt>
          <dd>{{ detail.operator_id ? `#${detail.operator_id}` : '—' }}</dd>
          <dt>处理时间</dt>
          <dd>
            {{
              detail.resolved_at ? formatCaseTime(detail.resolved_at) : '—'
            }}
          </dd>
          <template v-if="detail.effective_at"
            ><dt>开通时间</dt>
            <dd>{{ formatCaseTime(detail.effective_at) }}</dd></template
          >
          <dt>处理原因</dt>
          <dd>{{ detail.reason }}</dd>
          <dt>核实依据</dt>
          <dd>{{ detail.evidence }}</dd>
        </dl>
      </template>
      <template v-else-if="staged">
        <Alert
          type="warning"
          show-icon
          :message="
            staged.decision === 'settle'
              ? `从账面余额扣除 ${detail.amount} ${detail.currency}，核销预留库存。可用余额不会再次减少。`
              : `恢复可用余额 ${detail.amount} ${detail.currency}，释放预留库存，不产生扣款或退款流水。`
          "
        />
        <p v-if="staged.decision === 'settle'">
          实际开通时间 {{ formatCaseTime(staged.effective_at) }}
        </p>
        <p>处理原因 · {{ staged.reason }}</p>
        <p>核实依据 · {{ staged.evidence }}</p>
        <Checkbox v-model:checked="verified" :disabled="saving">
          {{
            staged.decision === 'settle'
              ? '我已核实服务确已开通，且开通时间准确。'
              : '我已核实服务未开通，且之后也不会生效。'
          }}
        </Checkbox>
      </template>
      <template v-else>
        <Alert
          type="info"
          show-icon
          message="结果未核实前请保留冻结。仅填写脱敏材料，请勿输入凭据、私聊原文、个人身份或访问链接。"
        />
        <label
          >处理原因<Textarea
            v-model:value="reason"
            aria-label="处理原因"
            :maxlength="500"
            :rows="2"
        /></label>
        <label
          >核实依据<Textarea
            v-model:value="evidence"
            aria-label="核实依据"
            :maxlength="500"
            :rows="2"
        /></label>
        <label
          >实际开通时间（仅结算时必填）
          <Input
            v-model:value="effective"
            aria-label="实际开通时间"
            placeholder="例 2025-01-01 08:00:00.123456"
          />
          <span class="text-muted-foreground text-xs">
            填写北京时间，或粘贴带时区的回执时间。秒后最多保留六位小数。
          </span>
        </label>
      </template>
    </div>
    <template #footer>
      <div class="flex flex-wrap justify-end gap-2">
        <Button :disabled="saving" @click="emit('close')">关闭</Button>
        <template v-if="staged">
          <Button :disabled="saving" @click="resetChoice">返回核对</Button>
          <Button
            type="primary"
            danger
            :loading="saving"
            :disabled="!verified || saving"
            @click="submit"
          >
            {{ staged.decision === 'settle' ? '确认结算' : '确认解冻' }}
          </Button>
        </template>
        <template v-else-if="detail?.status === 'manual'">
          <Button @click="stage('release')">核实未开通并解冻</Button>
          <Button type="primary" @click="stage('settle')"
            >核实已开通并结算</Button
          >
        </template>
        <Button v-else-if="!detail" :loading="loading" @click="read"
          >重新读取</Button
        >
      </div>
    </template>
  </Modal>
</template>

<style scoped>
.facts {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  gap: 0.5rem 1rem;
  margin: 0;
}

.facts dt {
  color: var(--bot-muted);
}
.facts dd {
  margin: 0;
  overflow-wrap: anywhere;
}
</style>
