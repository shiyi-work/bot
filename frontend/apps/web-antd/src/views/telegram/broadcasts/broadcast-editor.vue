<script setup lang="ts">
import type { BroadcastPreview } from '#/api/broadcasts';

import { computed, onBeforeUnmount, shallowRef, watch } from 'vue';

import { Alert, Button, Input, message, Modal } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { createBroadcastApi, previewBroadcastApi } from '#/api/broadcasts';

import TaskReadiness from '../components/task-readiness.vue';
import { TELEGRAM_TEXT_LIMIT, telegramTextLength } from '../telegram-text';

const props = defineProps<{ bot: number }>();
const emit = defineEmits<{ created: [] }>();
const text = shallowRef('');
const count = computed(() => telegramTextLength(text.value));
const preview = shallowRef<BroadcastPreview>();
const loading = shallowRef(false);
const blocked = shallowRef(false);
const submitting = shallowRef(false);
const warning = shallowRef('');
const uncertain = shallowRef(false);
let revision = 0;

function invalidate() {
  revision++;
  loading.value = false;
  warning.value = '';
  uncertain.value = false;
  preview.value = undefined;
}

watch(text, invalidate, { flush: 'sync' });
watch(blocked, (unavailable) => {
  if (unavailable && !uncertain.value && !submitting.value) invalidate();
});
onBeforeUnmount(invalidate);

async function prepare() {
  if (
    blocked.value ||
    loading.value ||
    !text.value.trim() ||
    count.value > TELEGRAM_TEXT_LIMIT
  )
    return;
  const request = ++revision;
  loading.value = true;
  warning.value = '';
  try {
    const data = await previewBroadcastApi({
      bot: props.bot,
      text: text.value,
    });
    if (request !== revision) return;
    if (data.bot !== props.bot || data.text !== text.value) throw new Error();
    if (!data.total || !data.confirmation) {
      warning.value = '暂无可确认的私聊用户。用户下次主动私聊后会加入名单。';
      return;
    }
    preview.value = data;
  } catch (error) {
    if (request === revision)
      warning.value = botApiErrorMessage(error, '无法获取预览，请稍后重试。');
  } finally {
    if (request === revision) loading.value = false;
  }
}

async function submit() {
  const data = preview.value;
  if (
    !data?.confirmation ||
    submitting.value ||
    (blocked.value && !uncertain.value)
  )
    return;
  submitting.value = true;
  const request = revision;
  try {
    const result = await createBroadcastApi({
      bot: data.bot,
      confirmation: data.confirmation,
      text: data.text,
    });
    if (request !== revision) return;
    if (
      result.bot !== data.bot ||
      result.telegram_bot_id !== data.telegram_bot_id ||
      result.text !== data.text
    )
      throw new Error();
    text.value = '';
    message.success('群发任务已提交，可在发送记录中查看进度。');
    emit('created');
  } catch (error) {
    if (request !== revision) return;
    if (
      !uncertain.value &&
      error instanceof BotApiError &&
      error.status &&
      [400, 401, 403, 404, 409].includes(error.status)
    ) {
      invalidate();
      warning.value = botApiErrorMessage(error, '无法提交，请核对后重新预览。');
    } else {
      // 结果未知时保留原确认凭证。重试只能返回或创建同一批次。
      uncertain.value = true;
    }
  } finally {
    submitting.value = false;
  }
}

function close() {
  if (submitting.value) return;
  if (uncertain.value) {
    text.value = '';
    warning.value = '上次提交结果未确认，请先核对发送记录，避免重复群发。';
    emit('created');
  } else invalidate();
}
</script>

<template>
  <div class="mt-5">
    <TaskReadiness
      class="mb-3"
      service="broadcast"
      @blocked="blocked = $event"
    />
    <div class="management-toolbar mb-2">
      <label for="broadcast-text" class="font-medium">消息正文</label>
      <span
        class="text-sm tabular-nums"
        :class="
          count > TELEGRAM_TEXT_LIMIT
            ? 'text-destructive'
            : 'text-muted-foreground'
        "
        >{{ count }} / {{ TELEGRAM_TEXT_LIMIT }}</span
      >
    </div>
    <Input.TextArea
      id="broadcast-text"
      v-model:value="text"
      :disabled="submitting || uncertain"
      placeholder="输入要发送的纯文本，可换行。"
      :auto-size="{ minRows: 5, maxRows: 14 }"
    />
    <Alert
      v-if="warning"
      class="mt-4"
      :message="warning"
      type="warning"
      show-icon
    />
    <div class="management-toolbar mt-4">
      <span class="text-sm text-muted-foreground"
        >预览只核对名单，确认后才会排队发送。</span
      >
      <Button
        type="primary"
        :loading="loading"
        :disabled="
          blocked || !text.trim() || count > TELEGRAM_TEXT_LIMIT || !!preview
        "
        @click="prepare"
      >
        预览群发
      </Button>
    </div>
  </div>
  <Modal
    :open="!!preview"
    title="确认群发"
    :ok-text="uncertain ? '重试原请求' : '确认发送'"
    :cancel-text="uncertain ? '查看记录' : '返回编辑'"
    :mask-closable="false"
    :closable="!submitting"
    :keyboard="!submitting"
    :cancel-button-props="{ disabled: submitting }"
    :confirm-loading="submitting"
    @cancel="close"
    @ok="submit"
  >
    <template v-if="preview">
      <p>{{ preview.bot_name }} · Telegram ID {{ preview.telegram_bot_id }}</p>
      <p class="mt-2">
        预计发送给 <strong>{{ preview.total }}</strong> 位私聊用户
      </p>
      <div class="preview my-4">{{ preview.text }}</div>
      <Alert
        v-if="uncertain"
        type="warning"
        show-icon
        message="提交结果未知。重试会沿用原请求，不会重复创建任务。"
      />
      <p v-else class="text-sm text-muted-foreground">
        已发出的消息无法撤回。实际发送人数取决于用户状态和 Telegram 回执。
      </p>
    </template>
  </Modal>
</template>

<style scoped>
.preview {
  max-height: 42vh;
  padding: 1rem;
  overflow: auto;
  line-height: 1.65;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  background: var(--bot-raised);
  border-radius: 0.75rem;
}
</style>
