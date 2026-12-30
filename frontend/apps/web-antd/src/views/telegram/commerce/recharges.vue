<script lang="ts" setup>
import type { EntityOption } from '../use-entity-options';

import type { RechargeBot } from '#/api/commerce-recharges';

import { computed, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import { Alert, Button, Card, Modal, Tag } from 'ant-design-vue';

import { getRechargeBotsApi } from '#/api/commerce-recharges';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import TaskReadiness from '../components/task-readiness.vue';
import EntitySelect from '../entity-select.vue';
import { useEntityOptions } from '../use-entity-options';
import CdkRechargeManager from './cdk-recharge-manager.vue';
import RechargeAddressSettings from './recharge-address-settings.vue';
import RechargeOrders from './recharge-orders.vue';

const auth = useAuthStore();
const canRead = computed(() => auth.can('commerce.recharges'));
const canReadCdks = computed(() => auth.can('commerce.orders.read'));
const showCdks = shallowRef(false);
const route = useRoute();
const router = useRouter();
const bot = shallowRef<RechargeBot>();
// 只有未指定机器人时才查询全量，错误链接或加载失败都不能扩大查询范围。
const allBots = computed(
  () =>
    route.name === 'CommerceRechargeReview' && route.query.bot === undefined,
);

const {
  error,
  hasMore,
  listLoading,
  loadMore,
  options,
  reset,
  resolve,
  search,
  selectionLoading,
} = useEntityOptions({
  find: async (id) => {
    const result = await getRechargeBotsApi({ id });
    return result.results[0];
  },
  label: (item) => `${item.name} · #${item.id}`,
  list: getRechargeBotsApi,
});

async function restoreBot() {
  showCdks.value = false;
  bot.value = undefined;
  if (!canRead.value || route.name !== 'CommerceRechargeReview') {
    reset();
    return;
  }
  const selected = await resolve(route.query.bot);
  if (selected && String(selected.id) === route.query.bot) bot.value = selected;
}

function changeBot(option?: EntityOption) {
  const id = option?.value.toString();
  if (id === route.query.bot) return restoreBot();
  return router.replace({
    path: route.path,
    query: { ...route.query, bot: id },
  });
}

watch(
  [
    () => auth.session?.user?.id,
    () => route.name,
    () => route.query.bot,
    canRead,
  ],
  ([user], [previousUser]) => {
    if (user !== previousUser) reset();
    return restoreBot();
  },
  { immediate: true },
);
</script>

<template>
  <ManagementPage
    title="充值管理"
    description="链上充值按收款地址、币种和精确金额匹配，核验通过后入账。站内充值码可独立管理。"
  >
    <Alert
      v-if="!canRead"
      show-icon
      type="warning"
      message="当前账号无权查看充值记录。"
    />
    <template v-else>
      <Card class="mb-5">
        <TaskReadiness class="mb-3" service="recharge" />
        <div class="management-toolbar">
          <div class="management-toolbar-actions">
            <h2 class="mr-2 text-base font-semibold">机器人</h2>
            <EntitySelect
              allow-clear
              class="w-56 max-w-full"
              :has-more="hasMore"
              :loading="listLoading || selectionLoading"
              :options="options"
              :placeholder="allBots || bot ? '全部机器人' : '选择机器人'"
              :value="bot?.id"
              @load-more="loadMore"
              @search="search"
              @select="changeBot"
            />
            <Tag
              v-if="
                !auth.can('commerce.review') &&
                !auth.can('commerce.orders') &&
                !auth.can('commerce.recharges.handle')
              "
            >
              只读
            </Tag>
          </div>
          <Button v-if="bot && canReadCdks" @click="showCdks = true"
            >充值码管理</Button
          >
          <RechargeAddressSettings
            v-if="bot && auth.can('commerce.orders')"
            :key="bot.id"
            :bot="bot"
            @reload="restoreBot"
          />
          <span
            v-else-if="allBots && auth.can('commerce.orders')"
            class="text-muted-foreground text-sm"
          >
            选择单个机器人后可查看收款设置和充值码管理。
          </span>
        </div>
        <Alert
          v-if="error"
          class="mt-4"
          :message="
            error === 'invalid'
              ? '链接指定的机器人不存在或 ID 无效，请重新选择。'
              : '机器人加载失败，请重试。'
          "
          show-icon
          type="warning"
        >
          <template #action>
            <Button
              v-if="error === 'unavailable'"
              size="small"
              @click="restoreBot"
            >
              重试
            </Button>
            <Button v-else size="small" @click="changeBot()">
              查看全部机器人
            </Button>
          </template>
        </Alert>
      </Card>
      <Modal
        v-if="bot && canReadCdks && showCdks"
        open
        :title="'充值码管理 · ' + bot.name + ' #' + bot.id"
        :width="980"
        :footer="null"
        :mask-closable="false"
        @cancel="showCdks = false"
      >
        <CdkRechargeManager
          :key="bot.id"
          :bot="bot.id"
          :telegram-bot-id="bot.telegram_bot_id"
          @reload="restoreBot"
        />
      </Modal>
      <RechargeOrders
        v-if="allBots || bot"
        :key="`${auth.session?.user?.id ?? 'local'}:${bot?.id ?? 'all'}`"
        :bot="bot?.id"
      />
    </template>
  </ManagementPage>
</template>
