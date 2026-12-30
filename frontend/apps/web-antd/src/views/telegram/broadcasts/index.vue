<script setup lang="ts">
import type { EntityOption } from '../use-entity-options';

import type { TelegramBot } from '#/api/telegram-bots';

import { computed, reactive, shallowRef, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';

import { Alert, Button, Card } from 'ant-design-vue';

import { getTelegramBotApi, getTelegramBotsApi } from '#/api/telegram-bots';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import EntitySelect from '../entity-select.vue';
import { useEntityOptions } from '../use-entity-options';
import BroadcastEditor from './broadcast-editor.vue';
import BroadcastHistory from './broadcast-history.vue';

const auth = useAuthStore();
const route = useRoute();
const router = useRouter();
const allowed = computed(() => auth.can('broadcasts.manage'));
const paused = computed(
  () => !auth.moduleEnabled('telegram') || !auth.moduleEnabled('broadcasts'),
);
const current = shallowRef<TelegramBot>();
const history = shallowRef<InstanceType<typeof BroadcastHistory>>();
const bots = reactive(
  useEntityOptions({
    find: getTelegramBotApi,
    label: (bot) => `${bot.name} · #${bot.id}`,
    list: getTelegramBotsApi,
  }),
);
let revision = 0;

async function restore() {
  const request = ++revision;
  current.value = undefined;
  bots.reset();
  if (!allowed.value || route.name !== 'TelegramBroadcasts') return;
  const bot = await bots.resolve(route.query.bot);
  if (request === revision) current.value = bot;
}

function select(option?: EntityOption) {
  if (!option) return;
  const bot = String(option.value);
  if (route.query.bot === bot) return restore();
  return router.replace({ name: 'TelegramBroadcasts', query: { bot } });
}

watch(
  [
    allowed,
    () => auth.session?.user?.id,
    () => route.name,
    () => route.query.bot,
  ],
  restore,
  { immediate: true },
);
</script>

<template>
  <ManagementPage
    title="消息群发"
    description="向曾主动私聊所选机器人的用户发送一条消息。仅在群内出现的用户和其他机器人不会收到。"
  >
    <Alert
      v-if="!allowed"
      type="warning"
      message="当前账号无群发权限。"
      show-icon
    />
    <template v-else>
      <Card>
        <Alert
          v-if="paused"
          class="mb-4"
          type="warning"
          show-icon
          message="群发已暂停。请选择机器人，取消不再需要的群发，再恢复投递。"
        />
        <div class="management-toolbar-actions">
          <span class="font-medium">发送机器人</span>
          <EntitySelect
            class="bot-select"
            :value="current?.id"
            :options="bots.options"
            :loading="bots.selectionLoading || bots.listLoading"
            :has-more="bots.hasMore"
            placeholder="选择机器人"
            @select="select"
            @search="bots.search"
            @load-more="bots.loadMore"
          />
          <span v-if="current" class="text-sm text-muted-foreground">
            {{ current.username ? `@${current.username} · ` : '' }}
            Telegram ID {{ current.telegram_id ?? '未同步' }}
          </span>
        </div>
        <Alert
          v-if="bots.error"
          class="mt-4"
          :message="
            bots.error === 'invalid'
              ? '机器人不存在或链接无效，请重新选择。'
              : '加载机器人失败，请重试。'
          "
          type="error"
          show-icon
        >
          <template #action>
            <Button size="small" @click="restore">重新加载</Button>
          </template>
        </Alert>
        <template v-else-if="current && !paused">
          <BroadcastEditor
            v-if="
              current.enabled &&
              current.credential_configured &&
              current.telegram_id
            "
            :key="current.id"
            :bot="current.id"
            @created="history?.showLatest()"
          />
          <Alert
            v-else
            class="mt-4"
            type="warning"
            message="请先启用机器人、配置令牌并等待轮询同步身份，再刷新此页。"
            show-icon
          >
            <template #action>
              <Button size="small" @click="restore">刷新</Button>
            </template>
          </Alert>
        </template>
        <p
          v-else-if="!current"
          class="mt-4 text-sm text-muted-foreground"
          role="status"
        >
          {{
            bots.selectionLoading
              ? '正在核对机器人…'
              : paused
                ? '选择机器人后即可核对待发群发。'
                : '选择机器人后即可编辑消息、预览人数和查看发送记录。'
          }}
        </p>
      </Card>
      <BroadcastHistory
        v-if="current"
        :key="`${auth.session?.user?.id ?? 'local'}:${current.id}`"
        ref="history"
        :bot="current.id"
        :pending-only="paused"
      />
    </template>
  </ManagementPage>
</template>

<style scoped>
.bot-select {
  width: min(100%, 22rem);
}
</style>
