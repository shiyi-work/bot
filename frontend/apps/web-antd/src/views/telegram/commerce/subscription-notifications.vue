<script setup lang="ts">
import type { TableColumnsType } from 'ant-design-vue';

import type {
  GroupTestRequest,
  SubscriptionGroup,
  SubscriptionGroupBot,
} from '#/api/commerce-subscription-group';

import { computed, shallowRef, watch } from 'vue';

import { Alert, Button, Card, Checkbox, Select, Table, Tag } from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import {
  getSubscriptionGroupApi,
  saveSubscriptionGroupApi,
  testSubscriptionGroupApi,
} from '#/api/commerce-subscription-group';

import ManagementPage from '../components/management-page.vue';
import { createRequestId } from './commerce-request-id';
import SubscriptionNoticeResult from './subscription-notice-result.vue';
import { useSubscriptionOperator } from './use-subscription-operator';

type Confirmation =
  | { chat_id: null | string; kind: 'bind'; version: string }
  | { kind: 'test'; name: string; request: GroupTestRequest; unknown: boolean };

const operator = useSubscriptionOperator('group');
const group = shallowRef<SubscriptionGroup>();
const selected = shallowRef<string>();
const confirmation = shallowRef<Confirmation>();
const checkedGroup = shallowRef(false);
const requiresCheck = computed(
  () => confirmation.value?.kind === 'test' && confirmation.value.unknown && !checkedGroup.value,
);
const loading = shallowRef(false);
const saving = shallowRef(false);
const error = shallowRef('');
const result = shallowRef('');
const busy = computed(() => loading.value || saving.value);
const locked = computed(() => busy.value || !!confirmation.value);
const options = computed(
  () =>
    group.value?.groups.map((item) => ({
      label: `${item.title || '未命名群'} · ${item.chat_id}`,
      value: item.chat_id,
    })) ?? [],
);
const destination = computed(() =>
  options.value.find((item) => item.value === selected.value),
);
const currentTitle = computed(() =>
  group.value?.chat_id
    ? `${group.value.title || '原群已不可选'} · ${group.value.chat_id}`
    : '未绑定管理群',
);
const columns: TableColumnsType<SubscriptionGroupBot> = [
  { key: 'bot', title: '业务机器人', width: 190 },
  { key: 'ready', title: '通知条件', width: 196 },
  { key: 'test', title: '最近试发', width: 240 },
  { key: 'notice', title: '最近业务通知', width: 208 },
  { key: 'action', title: '操作', width: 130, fixed: 'right' },
];

let generation = 0;
let pendingRead: AbortController | undefined;
// 响应丢失时保留原请求编号；刷新后仍未查到结果，重试也只核对原请求。
const uncertain = new Map<number, GroupTestRequest>();

function apply(data: SubscriptionGroup) {
  for (const [id, request] of uncertain) {
    const bot = data.bots.find((item) => item.id === id);
    if (
      data.version !== request.version ||
      bot?.telegram_bot_id !== request.telegram_bot_id ||
      bot.last_test?.request_id === request.request_id
    )
      uncertain.delete(id);
  }
  group.value = data;
  selected.value = data.chat_id ?? undefined;
}

async function load() {
  if (!operator.value || saving.value) return;
  const current = ++generation;
  pendingRead?.abort();
  const controller = new AbortController();
  pendingRead = controller;
  loading.value = true;
  confirmation.value = undefined;
  error.value = '';
  result.value = '';
  try {
    const data = await getSubscriptionGroupApi(controller.signal);
    if (current === generation) apply(data);
  } catch (cause) {
    if (current !== generation) return;
    group.value = undefined;
    error.value = botApiErrorMessage(cause, '未能读取管理群，请刷新重试。');
  } finally {
    if (current === generation) loading.value = false;
  }
}

function canTest(bot: SubscriptionGroupBot) {
  return Boolean(
    group.value?.chat_id &&
    group.value.chat_id === selected.value &&
    bot.ready &&
    bot.telegram_bot_id &&
    !['pending', 'sending'].includes(bot.last_test?.status ?? ''),
  );
}

function bind(clear: boolean) {
  const data = group.value;
  const target = clear ? null : destination.value?.value;
  if (
    !operator.value ||
    locked.value ||
    !data ||
    target === undefined ||
    (clear && !data.chat_id)
  )
    return;
  confirmation.value = {
    kind: 'bind',
    chat_id: target,
    version: data.version,
  };
}

function test(id: number) {
  const data = group.value;
  const bot = data?.bots.find((item) => item.id === id);
  if (
    !operator.value ||
    locked.value ||
    !data ||
    !bot?.telegram_bot_id ||
    !canTest(bot)
  )
    return;
  checkedGroup.value = false;
  confirmation.value = {
    kind: 'test',
    name: bot.name,
    unknown: bot.last_test?.status === 'unknown',
    request: uncertain.get(id) ?? {
      bot: id,
      request_id: createRequestId(),
      telegram_bot_id: bot.telegram_bot_id,
      version: data.version,
    },
  };
}

async function confirm() {
  const choice = confirmation.value;
  const original = group.value;
  if (!operator.value || busy.value || requiresCheck.value || !choice || !original) return;
  const current = ++generation;
  saving.value = true;
  result.value = '';
  error.value = '';
  try {
    if (choice.kind === 'bind') {
      const data = await saveSubscriptionGroupApi({
        chat_id: choice.chat_id,
        version: choice.version,
      });
      if (current !== generation) return;
      if (data.chat_id !== choice.chat_id) throw new Error('管理群回执不符');
      apply(data);
      result.value = data.chat_id
        ? '已保存管理群，请逐台核对通知条件。'
        : '已解除管理群绑定。';
    } else {
      const req = choice.request;
      const notice = await testSubscriptionGroupApi(req);
      if (current !== generation) return;
      if (notice.request_id !== req.request_id || notice.kind !== 'test')
        throw new Error('试发回执不符');
      uncertain.delete(req.bot);
      group.value = {
        ...original,
        bots: original.bots.map((bot) =>
          bot.id === req.bot ? { ...bot, last_test: notice } : bot,
        ),
      };
      result.value =
        '已取得试发记录。请刷新进度，并在管理群核对发件机器人和实际收件。';
    }
  } catch (cause) {
    if (current !== generation) return;
    const code = cause instanceof BotApiError ? cause.status : undefined;
    if (code === 400) {
      error.value = botApiErrorMessage(cause, '请核对管理群和机器人。');
      return;
    }
    group.value = undefined;
    if (code === 401 || code === 403) {
      uncertain.clear();
      error.value = '登录或管理权限已失效。';
    } else if (code === 409 || code === 404) {
      error.value = '管理群或机器人已变化，请刷新后重新核对。';
    } else {
      if (choice.kind === 'test')
        uncertain.set(choice.request.bot, choice.request);
      error.value = '未能确认提交结果，请刷新记录后核对，不要重复发送。';
    }
  } finally {
    if (current === generation) {
      saving.value = false;
      confirmation.value = undefined;
    }
  }
}

watch(
  operator,
  () => {
    generation++;
    pendingRead?.abort();
    uncertain.clear();
    group.value = undefined;
    confirmation.value = undefined;
    selected.value = undefined;
    saving.value = false;
    loading.value = false;
    error.value = '';
    result.value = '';
    void load();
  },
  { immediate: true, flush: 'sync' },
);
</script>

<template>
  <ManagementPage
    title="订阅管理群"
    description="所有业务机器人共用一个内部管理群。订单所属机器人发送脱敏提醒，群内无法结算或解冻。"
  >
    <Alert
      v-if="!operator"
      type="warning"
      show-icon
      message="请使用具名员工超级管理员账号并确认订阅模块已开启。"
    />
    <Card v-else :key="operator" title="全局通知设置">
      <template #extra
        ><Button :disabled="saving" :loading="loading" @click="load"
          >刷新进度</Button
        ></template
      >
      <Alert
        v-if="error"
        :message="error"
        show-icon
        type="error"
        class="mb-3"
      />
      <Alert
        v-if="result"
        :message="result"
        show-icon
        type="info"
        class="mb-3"
      />
      <template v-if="group">
        <p class="break-all font-medium">当前管理群 · {{ currentTitle }}</p>
        <div class="my-3 flex flex-wrap items-center gap-2">
          <Select
            v-model:value="selected"
            aria-label="选择管理群"
            :disabled="locked"
            class="w-80 max-w-full"
            :options="options"
            placeholder="选择已关联的内部管理群"
          />
          <Button
            type="primary"
            :disabled="locked || !destination"
            @click="bind(false)"
          >
            {{
              group.chat_id && selected === group.chat_id
                ? '重新核对机器人'
                : '绑定管理群'
            }}
          </Button>
          <Button
            v-if="group.chat_id"
            danger
            :disabled="locked"
            @click="bind(true)"
            >解除绑定</Button
          >
        </div>
        <p class="text-sm text-muted-foreground">
          请先核实群成员和各机器人发言权限。新增或更换机器人后，重新核对同一群的关联。测试请求受理后，还需在群内核对收件。
        </p>
        <p class="text-sm text-muted-foreground">
          转人工时立即提醒，满 1 小时仍待处理则再次提醒。之后每 24
          小时按机器人汇总，待办清零后停止。
        </p>
        <Table
          class="mt-4"
          :columns="columns"
          row-key="id"
          :data-source="group.bots"
          :scroll="{ x: 964 }"
          :pagination="false"
          :locale="{ emptyText: '尚无可用机器人' }"
        >
          <template #bodyCell="{ column, record }">
            <div v-if="column.key === 'bot'" class="break-all">
              <strong>{{ record.name }} · #{{ record.id }}</strong>
              <div class="text-xs text-muted-foreground">
                Telegram ID {{ record.telegram_bot_id ?? '未同步' }}
              </div>
            </div>
            <template v-else-if="column.key === 'ready'">
              <Tag :color="record.ready ? 'success' : 'warning'">{{
                record.ready ? '具备试发条件' : '暂不可发'
              }}</Tag>
              <div v-if="record.reason" class="mt-1 text-xs">
                {{ record.reason }}
              </div>
            </template>
            <SubscriptionNoticeResult
              v-else-if="column.key === 'test'"
              :notice="record.last_test"
            />
            <SubscriptionNoticeResult
              v-else-if="column.key === 'notice'"
              :notice="record.last_notice"
            />
            <Button
              v-else-if="column.key === 'action'"
              :disabled="locked || !canTest(record as SubscriptionGroupBot)"
              size="small"
              @click="test(record.id)"
            >
              {{ uncertain.has(record.id) ? '重试原请求' : '发送测试通知' }}
            </Button>
          </template>
        </Table>
        <div v-if="confirmation" class="mt-4 grid gap-3">
          <Alert
            v-if="confirmation.kind === 'test'"
            type="warning"
            show-icon
            :message="`确认由 ${confirmation.name}（#${confirmation.request.bot}）向 ${currentTitle} 发送一条测试通知？`"
          />
          <Alert
            v-else
            type="warning"
            show-icon
            :message="
              confirmation.chat_id
                ? `确认全局管理群为 ${destination?.label}？更换群或发件身份后，原关联下未发送的通知会被取消。`
                : `确认解除 ${currentTitle} 的绑定？所有机器人将停止向该群发送新提醒，冻结款和待办保留。`
            "
          />
          <Checkbox
            v-if="confirmation.kind === 'test' && confirmation.unknown"
            v-model:checked="checkedGroup"
            :disabled="saving"
          >
            上次试发结果未知。我已核对群内消息，确认需要发送一条新的测试通知。
          </Checkbox>
          <div class="flex flex-wrap justify-end gap-2">
            <Button :disabled="saving" @click="confirmation = undefined"
              >取消</Button
            >
            <Button
              type="primary"
              :loading="saving"
              :disabled="saving || requiresCheck"
              @click="confirm"
            >
              {{
                confirmation.kind === 'test'
                  ? '确认发送'
                  : confirmation.chat_id
                    ? '确认绑定'
                    : '确认解除'
              }}
            </Button>
          </div>
        </div>
      </template>
    </Card>
  </ManagementPage>
</template>
