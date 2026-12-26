<script lang="ts" setup>
import type { EntityOption } from '../use-entity-options';

import type {
  CommerceService,
  NewService,
  ServiceKind,
} from '#/api/commerce-services';

import { computed, onBeforeUnmount, reactive, shallowRef, watch } from 'vue';

import { Alert, Button, Input, Segmented, Switch } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { getRechargeBotsApi } from '#/api/commerce-recharges';
import {
  createCommerceServiceApi,
  updateCommerceServiceApi,
} from '#/api/commerce-services';
import { useAuthStore } from '#/store';

import ProductBotSelect from './product-bot-select.vue';
import { useServiceAccess } from './product-service-access';

const props = defineProps<{
  bot?: EntityOption;
  fixedBot: boolean;
  target?: CommerceService;
}>();
const emit = defineEmits<{ close: []; saved: [CommerceService] }>();
const auth = useAuthStore();
const owner = auth.session?.user?.id;
const access = useServiceAccess();
const current = props.target;
const bot = shallowRef(
  current
    ? { value: current.bot, label: `${current.bot_name} · #${current.bot}` }
    : props.bot,
);
const draft = reactive({
  description: current?.description ?? '',
  enabled: current?.enabled ?? true,
  key: current?.key ?? '',
  kind: current?.kind ?? ('reminder' as ServiceKind),
  name: current?.name ?? '',
});
const identity = shallowRef<string>();
const checking = shallowRef(false);
const saving = shallowRef(false);
const error = shallowRef('');
const replay = shallowRef<NewService>();
const stale = shallowRef(false);
const locked = computed(() => saving.value || stale.value || !!replay.value);
let active = true;

watch(
  () => bot.value?.value,
  async (id, _, onCleanup) => {
    let valid = true;
    onCleanup(() => {
      valid = false;
    });
    identity.value = undefined;
    error.value = '';
    checking.value = !!id;
    if (!id) return;
    try {
      const { results } = await getRechargeBotsApi({ id, page_size: 1 });
      if (!valid) return;
      const telegramId = results.find(
        (entry) => entry.id === id,
      )?.telegram_bot_id;
      if (!telegramId || (current && current.telegram_bot_id !== telegramId)) {
        error.value = '机器人身份未同步或已换绑，请先核对机器人。';
        return;
      }
      identity.value = telegramId;
    } catch (cause) {
      if (valid)
        error.value = botApiErrorMessage(
          cause,
          '身份核对失败，请返回列表重试。',
        );
    } finally {
      if (valid) checking.value = false;
    }
  },
  { immediate: true },
);

function canSubmit() {
  return active && access.value && auth.session?.user?.id === owner;
}

async function save() {
  const id = bot.value?.value;
  const telegramId = identity.value;
  if (!canSubmit() || saving.value || stale.value || !id || !telegramId) return;
  if (!draft.name.trim()) {
    error.value = '请输入服务名称。';
    return;
  }
  if (!/^[a-zA-Z0-9_-]{1,64}$/.test(draft.key.trim())) {
    error.value = '服务编号仅支持 1 至 64 位字母、数字、短横线和下划线。';
    return;
  }
  const fields = {
    name: draft.name.trim(),
    description: draft.description.trim(),
    enabled: draft.kind === 'reminder' && draft.enabled,
  };
  saving.value = true;
  error.value = '';
  try {
    let result: CommerceService;
    if (current) {
      result = await updateCommerceServiceApi(current, fields);
    } else {
      // 创建结果未知时固定机器人身份、服务编号和内容，只允许原样重试。
      replay.value ??= {
        ...fields,
        bot: id,
        key: draft.key.trim(),
        kind: draft.kind,
        telegram_bot_id: telegramId,
      };
      result = await createCommerceServiceApi(replay.value);
    }
    if (!canSubmit()) return;
    if (
      !result.id ||
      !result.revision ||
      result.bot !== id ||
      result.telegram_bot_id !== telegramId ||
      result.kind !== draft.kind ||
      result.key !== draft.key.trim() ||
      (current && current.id !== result.id)
    )
      throw new Error('服务回执与提交目标不一致');
    emit('saved', result);
  } catch (cause) {
    if (!canSubmit()) return;
    const status = cause instanceof BotApiError ? cause.status : undefined;
    if (status === 400) {
      replay.value = undefined;
      error.value = botApiErrorMessage(cause, '请核对服务信息。');
    } else if (current || [403, 404, 409].includes(status ?? 0)) {
      stale.value = true;
      error.value = botApiErrorMessage(
        cause,
        '服务状态待核实，请返回并刷新列表。',
      );
    } else {
      error.value = '尚未确认创建结果。请重试原请求或返回列表核对。';
    }
  } finally {
    saving.value = false;
  }
}
onBeforeUnmount(() => {
  active = false;
});
</script>

<template>
  <form class="grid min-w-0 gap-4" @submit.prevent="save">
    <div class="grid min-w-0 gap-1">
      <span>所属机器人</span>
      <strong v-if="current || fixedBot" class="break-all">{{
        bot?.label
      }}</strong>
      <ProductBotSelect v-else v-model="bot" :disabled="locked" />
      <span v-if="checking" class="text-muted-foreground text-xs"
        >正在核对机器人身份…</span
      >
      <span v-else-if="identity" class="text-muted-foreground text-xs"
        >Telegram ID {{ identity }}</span
      >
    </div>
    <Segmented
      v-model:value="draft.kind"
      block
      aria-label="服务类型"
      role="radiogroup"
      :disabled="!!current || locked"
      :options="[
        { label: '私人定时提醒', value: 'reminder' },
        { label: '外部 API', value: 'external' },
      ]"
    />
    <div class="grid gap-1">
      <label for="service-key">服务编号</label>
      <Input
        id="service-key"
        v-model:value="draft.key"
        aria-label="服务编号"
        :disabled="!!current || locked"
        :maxlength="64"
        placeholder="例如 private-reminder"
      />
      <span class="text-muted-foreground text-xs"
        >同一机器人的不同套餐可共用此编号。保存后不能更换编号、类型或机器人。</span
      >
    </div>
    <div class="grid gap-1">
      <label for="service-name">服务名称</label>
      <Input
        id="service-name"
        v-model:value="draft.name"
        aria-label="服务名称"
        :disabled="locked"
        :maxlength="128"
      />
    </div>
    <div class="grid gap-1">
      <label for="service-description">服务说明</label>
      <Input.TextArea
        id="service-description"
        v-model:value="draft.description"
        aria-label="服务说明"
        :rows="3"
        :maxlength="500"
        :disabled="locked"
      />
    </div>
    <Alert
      v-if="draft.kind === 'external'"
      show-icon
      type="info"
      message="外部 API 暂只保存草稿。接入验证完成前无法上架或收款。"
    />
    <div v-else class="flex flex-wrap items-center gap-2">
      <Switch
        v-model:checked="draft.enabled"
        :disabled="locked"
        aria-label="启用服务"
      />
      启用服务
      <span class="text-muted-foreground text-xs"
        >停用后停止新销售，已购期限保留。</span
      >
    </div>
    <Alert v-if="error" type="error" show-icon :message="error" />
    <div class="flex flex-wrap justify-end gap-2">
      <Button :disabled="saving" @click="emit('close')">返回列表</Button>
      <Button
        type="primary"
        html-type="submit"
        :disabled="!identity || stale || checking"
        :loading="saving"
      >
        {{ replay && !saving ? '重试原请求' : '保存服务' }}
      </Button>
    </div>
  </form>
</template>
