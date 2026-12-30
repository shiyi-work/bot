<script setup lang="ts">
import type { EntityOption } from '../use-entity-options';

import type {
  PrivateMessage,
  PrivateMessagePreview,
} from '#/api/private-message';
import type { TelegramBot } from '#/api/telegram-bots';

import { computed, onBeforeUnmount, shallowRef, watch } from 'vue';

import { Alert, Button, Input, message, Modal } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  previewPrivateMessageApi,
  sendPrivateMessageApi,
} from '#/api/private-message';

import TaskReadiness from '../components/task-readiness.vue';
import { TELEGRAM_TEXT_LIMIT, telegramTextLength } from '../telegram-text';

const props = defineProps<{ bot: TelegramBot; recipient: EntityOption }>();
const emit = defineEmits<{ locked: [state: boolean]; refresh: [] }>();
const text = shallowRef('');
const count = computed(() => telegramTextLength(text.value));
const preview = shallowRef<PrivateMessagePreview>();
const warning = shallowRef('');
const preparing = shallowRef(false);
const blocked = shallowRef(false);
const submitting = shallowRef(false);
const uncertain = shallowRef(false);
const locked = computed(() => submitting.value || uncertain.value);
let pending: AbortController | undefined;
let disposed = false;

function edit(value: string) {
  if (locked.value) return;
  pending?.abort();
  preparing.value = false;
  preview.value = undefined;
  warning.value = '';
  text.value = value;
}

function matches(data: PrivateMessage | PrivateMessagePreview) {
  return (
    data.bot === props.bot.id &&
    data.telegram_bot_id === String(props.bot.telegram_id) &&
    data.user === props.recipient.value &&
    data.text === text.value &&
    data.total === 1
  );
}

watch(blocked, (unavailable) => {
  if (unavailable && !locked.value) edit(text.value);
});

async function prepare() {
  if (
    disposed ||
    blocked.value ||
    locked.value ||
    preparing.value ||
    preview.value ||
    !text.value.trim() ||
    count.value > TELEGRAM_TEXT_LIMIT
  )
    return;
  const controller = new AbortController();
  pending = controller;
  preparing.value = true;
  warning.value = '';
  try {
    const data = await previewPrivateMessageApi(
      { bot: props.bot.id, user: props.recipient.value, text: text.value },
      controller.signal,
    );
    if (controller.signal.aborted) return;
    if (
      !matches(data) ||
      typeof data.confirmation !== 'string' ||
      !data.confirmation.trim()
    ) {
      warning.value = '预览与当前收件人、机器人或正文不一致，请重新核对。';
      return;
    }
    preview.value = data;
  } catch (error) {
    if (!controller.signal.aborted)
      warning.value = botApiErrorMessage(error, '无法预览私聊消息，请重试。');
  } finally {
    if (!controller.signal.aborted) preparing.value = false;
  }
}

function finish() {
  uncertain.value = false;
  preview.value = undefined;
  text.value = '';
  emit('locked', false);
}

async function submit() {
  const data = preview.value;
  if (
    disposed ||
    submitting.value ||
    (blocked.value && !uncertain.value) ||
    !data?.confirmation ||
    !matches(data)
  )
    return;
  submitting.value = true;
  emit('locked', true);
  try {
    const result = await sendPrivateMessageApi({
      bot: data.bot,
      confirmation: data.confirmation,
      text: data.text,
      user: data.user,
    });
    if (disposed) return;
    if (!matches(result) || !result.request_id) throw new Error();
    finish();
    message.success('私聊消息已提交，请在发送记录中查看状态。');
    emit('refresh');
  } catch (error) {
    if (disposed) return;
    if (
      !uncertain.value &&
      error instanceof BotApiError &&
      error.status &&
      [400, 401, 403, 404, 409].includes(error.status)
    ) {
      preview.value = undefined;
      warning.value = botApiErrorMessage(error, '无法提交，请核对后重新预览。');
    } else {
      // 响应丢失或身份无法核实，只允许重试原请求。核对后结束会清空正文。
      uncertain.value = true;
      emit('refresh');
    }
  } finally {
    submitting.value = false;
    if (!disposed) emit('locked', uncertain.value);
  }
}

onBeforeUnmount(() => {
  disposed = true;
  pending?.abort();
});
</script>

<template>
  <div class="mt-5">
    <TaskReadiness
      class="mb-3"
      service="broadcast"
      @blocked="blocked = $event"
    />
    <div class="management-toolbar mb-2">
      <label for="private-message-text" class="font-medium">消息正文</label>
      <span
        class="text-sm tabular-nums"
        :class="
          count > TELEGRAM_TEXT_LIMIT
            ? 'text-destructive'
            : 'text-muted-foreground'
        "
      >
        {{ count }} / {{ TELEGRAM_TEXT_LIMIT }}
      </span>
    </div>
    <Input.TextArea
      id="private-message-text"
      :value="text"
      :disabled="locked"
      placeholder="输入要发送的纯文本，可换行。"
      :auto-size="{ minRows: 5, maxRows: 14 }"
      @update:value="edit"
    />
    <Alert
      v-if="warning"
      class="mt-4"
      type="warning"
      :message="warning"
      show-icon
    />
    <Alert
      v-if="uncertain"
      class="mt-4"
      type="warning"
      message="提交结果未知，请先核对下方发送记录。重试会沿用原确认凭证。"
      show-icon
    >
      <template #description>
        <div class="management-toolbar-actions mt-2">
          <Button :loading="submitting" @click="submit">重试原请求</Button>
          <Button :disabled="submitting" @click="finish"
            >已核对，清空本次消息</Button
          >
        </div>
      </template>
    </Alert>
    <div v-else class="management-toolbar mt-4">
      <span class="text-sm text-muted-foreground"
        >确认前请核对收件人，已发送的消息无法撤回。</span
      >
      <Button
        type="primary"
        :loading="preparing"
        :disabled="
          blocked ||
          !text.trim() ||
          count > TELEGRAM_TEXT_LIMIT ||
          !!preview ||
          locked
        "
        @click="prepare"
        >预览消息</Button
      >
    </div>
  </div>
  <Modal
    :open="!!preview && !uncertain"
    title="确认发送私聊消息"
    ok-text="确认发送"
    cancel-text="返回编辑"
    :mask-closable="false"
    :closable="!submitting"
    :keyboard="!submitting"
    :cancel-button-props="{ disabled: submitting }"
    :confirm-loading="submitting"
    @cancel="edit(text)"
    @ok="submit"
  >
    <template v-if="preview">
      <dl class="identity mt-4">
        <dt>机器人</dt>
        <dd>
          {{ preview.bot_name }} · Telegram ID {{ preview.telegram_bot_id }}
        </dd>
        <dt>收件人</dt>
        <dd>{{ recipient.label }}</dd>
      </dl>
      <div class="private-message-preview my-4">{{ preview.text }}</div>
      <p class="text-sm text-muted-foreground">
        只发送给上述一位用户。发送后无法撤回。
      </p>
    </template>
  </Modal>
</template>

<style scoped>
.identity {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 0.5rem 1rem;
  overflow-wrap: anywhere;
}

.identity dt {
  color: var(--bot-muted);
}

.identity dd {
  margin: 0;
}

.private-message-preview {
  max-height: 40vh;
  padding: 1rem;
  overflow: auto;
  line-height: 1.65;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--bot-raised);
  border-radius: 0.75rem;
}
</style>
