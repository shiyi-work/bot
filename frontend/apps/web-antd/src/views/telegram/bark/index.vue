<script lang="ts" setup>
import type { PrivateNoticeChannel } from '#/api/private-notices';
import type { TelegramBot } from '#/api/telegram-bots';

import { computed, onActivated, onDeactivated, shallowRef, watch } from 'vue';

import { Copy, ExternalLink } from '@vben/icons';

import { Alert, Button, Card, Empty, message, Tag } from 'ant-design-vue';

import { getBarkRuntimeStatusApi } from '#/api/bark-device';
import { getPrivateNoticeOverviewApi } from '#/api/private-notices';
import { getTelegramBotsApi } from '#/api/telegram-bots';
import { useAuthStore } from '#/store';

import ManagementPage from '../components/management-page.vue';
import { useLiveStatus } from '../use-live-status';
import DevicePanel from './device-panel.vue';

const auth = useAuthStore();
const canManageUsers = computed(
  () =>
    auth.can('directory.read') &&
    auth.can('settings.manage') &&
    auth.moduleEnabled('bark'),
);

const refresh = shallowRef(0);
const canReadSecretary = computed(
  () => auth.can('settings.manage') && auth.moduleEnabled('private_notices'),
);
// 个人投递和秘书模式相互独立，不用设备授权或另一条通道的开关推断心跳。
const runtime = useLiveStatus(
  () => auth.can('settings.manage') && auth.moduleEnabled('bark'),
  getBarkRuntimeStatusApi,
  () => refresh.value,
);
const overview = useLiveStatus(
  () => canReadSecretary.value,
  getPrivateNoticeOverviewApi,
  () => refresh.value,
);
const active = shallowRef(true);
const bots = shallowRef<null | TelegramBot[]>();
const copied = shallowRef(false);

const barkChannel = computed<PrivateNoticeChannel | undefined>(() =>
  overview.value?.channels.find((channel) => channel.channel === 'bark'),
);
const activeBots = computed(
  () => bots.value?.filter((bot) => bot.enabled && bot.username) ?? [],
);

function botUrl(bot: TelegramBot) {
  return `https://t.me/${bot.username.replace(/^@/, '')}`;
}

async function copyCommand() {
  try {
    await navigator.clipboard.writeText('/bark');
    copied.value = true;
    message.success('已复制 /bark 命令');
    window.setTimeout(() => {
      copied.value = false;
    }, 1600);
  } catch {
    message.error('复制失败，请手动输入 /bark');
  }
}

async function loadActiveBots(signal: AbortSignal): Promise<TelegramBot[]> {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const results: TelegramBot[] = [];
      let expectedCount: number | undefined;
      let lastPage = 1;
      for (let page = 1; page <= lastPage; page++) {
        const result = await getTelegramBotsApi(
          { enabled: true, page, page_size: 100 },
          { pageHandlesError: true, signal },
        );
        signal.throwIfAborted();
        expectedCount ??= result.count;
        lastPage = Math.ceil(expectedCount / 100);
        if (expectedCount !== result.count) {
          throw new Error('Bot 列表在分页读取期间发生变化。');
        }
        if (expectedCount > 0 && result.results.length === 0) {
          throw new Error('Bot 列表分页响应不完整。');
        }
        results.push(...result.results);
        if (results.length > expectedCount) {
          throw new Error('Bot 列表分页响应不完整。');
        }
        if (!result.next) {
          if (results.length !== expectedCount) {
            throw new Error('Bot 列表分页响应不完整。');
          }
          return results;
        }
        if (results.length >= expectedCount || page >= lastPage) {
          throw new Error('Bot 列表分页响应与总数不一致。');
        }
      }
    } catch (error) {
      if (signal.aborted || attempt === 1) throw error;
    }
  }
  throw new Error('Bot 列表分页响应不完整。');
}

const canReadBots = computed(
  () => auth.can('bots.read') && auth.moduleEnabled('telegram'),
);
watch(
  [active, canReadBots, () => auth.session?.user?.id],
  async ([visible, permitted], _, cleanup) => {
    bots.value = undefined;
    if (!visible || !permitted) return;
    const controller = new AbortController();
    cleanup(() => controller.abort());
    const result = await loadActiveBots(controller.signal).catch(() => null);
    if (!controller.signal.aborted) bots.value = result;
  },
  { immediate: true, flush: 'sync' },
);
onActivated(() => {
  active.value = true;
});
onDeactivated(() => {
  active.value = false;
});
</script>

<template>
  <ManagementPage
    description="按机器人和用户管理通知参数与 Bark 设备。设备密钥仅显示末四位。"
    title="Bark 通知"
  >
    <DevicePanel
      v-if="canManageUsers"
      :key="`${auth.session?.authenticated}:${auth.session?.user?.id}`"
      :runtime="runtime"
    />
    <Card
      :aria-busy="canReadBots && bots === undefined"
      class="bark-entry-card"
    >
      <template #title>
        <div class="management-toolbar">
          <h2 class="text-base font-semibold">私聊设备设置入口</h2>
          <div class="management-toolbar-actions">
            <Button
              size="small"
              aria-label="刷新 Bark 运行状态"
              @click="refresh++"
            >
              刷新状态
            </Button>
          </div>
        </div>
      </template>

      <div class="management-toolbar-actions mb-4" aria-live="polite">
        <template v-if="runtime">
          <template v-if="runtime.network_enabled">
            <Tag :color="runtime.worker_running ? 'success' : 'warning'">
              {{ runtime.worker_running ? '个人投递运行中' : '个人投递未就绪' }}
            </Tag>
            <Tag v-if="!auth.moduleEnabled('accounts')">账号模块已关闭</Tag>
            <Tag v-else-if="!runtime.account_network_enabled">
              账号监听暂不可用
            </Tag>
            <Tag
              v-else
              :color="runtime.listener_running ? 'success' : 'default'"
            >
              {{
                runtime.listener_running ? '私聊监听运行中' : '私聊监听未就绪'
              }}
            </Tag>
          </template>
          <Tag v-else color="warning">个人投递暂不可用</Tag>
        </template>
        <Tag v-else-if="runtime === null" color="warning">
          个人 Bark 推送状态不可用
        </Tag>
        <span v-else>正在读取个人 Bark 运行状态…</span>
      </div>
      <Alert
        message="完整密钥不会在后台展示或保存为可读文本。请勿将密钥发给客服或发送到群聊。"
        show-icon
        type="info"
      />

      <Alert
        v-if="!auth.moduleEnabled('telegram')"
        class="mt-4"
        type="warning"
        show-icon
        :message="
          auth.can('modules.manage')
            ? '机器人轮询与投递已关闭。若需通过私聊管理设备，请先在模块管理中开启，再核对机器人状态。'
            : '机器人轮询与投递已关闭。若需通过私聊管理设备，请联系管理员开启机器人轮询与投递并核对机器人状态。'
        "
      />
      <section v-else class="bark-steps" aria-label="Bark 设置步骤">
        <p>1. 打开 Bot 私聊，发送 <code>/bark</code>，点击「设置设备密钥」。</p>
        <p>
          2. 在 10 分钟内直接以纯文本发送设备密钥或官方 Bark
          链接，请勿转发消息。
        </p>
        <p>3. 在 Bot 返回的菜单中测试、暂停、恢复或解除设备绑定。</p>
        <p v-if="auth.moduleEnabled('accounts') && auth.moduleEnabled('bark')">
          4. 要接收个人私聊提醒，请在后台登录同一 Telegram 账号，再到
          <code>/bark</code> 开启私聊提醒，选择「推送内容」。
        </p>
      </section>

      <div v-if="auth.moduleEnabled('telegram')" class="bark-command">
        <code>/bark</code>
        <Button size="small" @click="copyCommand">
          <template #icon>
            <Copy :size="14" aria-hidden="true" />
          </template>
          {{ copied ? '已复制' : '复制命令' }}
        </Button>
      </div>

      <p
        v-if="
          canManageUsers &&
          auth.moduleEnabled('accounts') &&
          auth.moduleEnabled('telegram')
        "
        class="bark-status-note"
      >
        在「通知参数」中调整 Bark 私聊推送内容后，若要显示更多信息，须由本人在
        <code>/bark</code> 中确认。
      </p>
      <p v-if="!auth.can('bots.read')" class="bark-status-note">
        无权查看机器人列表，请联系管理员核对机器人读取权限。
      </p>
      <div v-else-if="activeBots.length > 0" class="bark-bot-list">
        <div v-for="bot in activeBots" :key="bot.id" class="bark-bot-row">
          <div class="bark-bot-name">
            <strong>{{ bot.name }}</strong>
            <span v-if="bot.username" class="bark-bot-username">
              @{{ bot.username.replace(/^@/, '') }}
            </span>
          </div>
          <div class="management-toolbar-actions">
            <a
              :href="botUrl(bot)"
              rel="noreferrer"
              target="_blank"
              :aria-label="`打开 ${bot.name} 的 Telegram 私聊`"
            >
              <ExternalLink :size="14" aria-hidden="true" />
              打开 Bot 私聊
            </a>
          </div>
        </div>
      </div>
      <Alert
        v-else-if="bots === null"
        class="mt-4"
        message="无法读取 Bot 列表，请刷新页面重试。"
        show-icon
        type="error"
      />
      <Empty
        v-else-if="bots"
        description="没有已同步用户名的启用 Bot，请先在机器人管理中确认 Bot 身份。"
      />
    </Card>

    <Card
      v-if="canReadSecretary"
      :aria-busy="overview === undefined"
      class="mt-5"
    >
      <template #title>
        <div class="management-toolbar">
          <h2 class="text-base font-semibold">秘书模式 Bark 投递状态</h2>
        </div>
      </template>
      <div v-if="barkChannel" class="bark-status-grid">
        <div>
          <span>已启用绑定</span>
          <strong>{{ barkChannel.enabled }}</strong>
        </div>
        <div>
          <span>待投递</span>
          <strong>{{ barkChannel.pending }}</strong>
        </div>
        <div>
          <span>近 24 小时成功</span>
          <strong>{{ barkChannel.sent_24h }}</strong>
        </div>
        <div>
          <span>近 24 小时失败</span>
          <strong>{{ barkChannel.failed_24h }}</strong>
        </div>
      </div>
      <Alert
        v-else-if="overview !== undefined"
        message="无法读取 Bark 状态，请检查秘书模式设置后刷新状态。"
        show-icon
        type="error"
      />
      <p class="bark-status-note">
        统计仅涵盖秘书模式的 Bark 渠道，不含个人设备绑定和个人推送。
      </p>
    </Card>
  </ManagementPage>
</template>

<style scoped>
.bark-steps {
  display: grid;
  gap: 0.55rem;
  margin: 1.25rem 0;
  line-height: 1.65;
  color: var(--bot-muted, var(--management-secondary));
}

.bark-steps p {
  margin: 0;
}

.bark-command {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem;
  align-items: center;
  padding: 0.8rem 1rem;
  background: var(--bot-canvas, var(--management-canvas));
  border: 1px solid var(--bot-border, var(--management-divider));
}

.bark-command code {
  font-weight: 650;
  color: var(--bot-accent, inherit);
}

.bark-bot-list {
  display: grid;
  gap: 0.75rem;
  margin-top: 1.25rem;
}

.bark-bot-row {
  display: flex;
  gap: 1rem;
  align-items: center;
  justify-content: space-between;
  padding: 0.8rem 0;
  border-top: 1px solid var(--bot-border, var(--management-divider));
}

.bark-bot-name {
  display: grid;
  gap: 0.2rem;
  min-width: 0;
}

.bark-bot-row a {
  display: inline-flex;
  flex: 0 0 auto;
  gap: 0.35rem;
  align-items: center;
  font-weight: 600;
  color: var(--bot-accent, inherit);
  white-space: nowrap;
}

.bark-bot-username,
.bark-status-note {
  font-size: 0.8125rem;
  color: var(--bot-muted, var(--management-secondary));
}

.bark-status-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 1rem;
}

.bark-status-grid > div {
  display: grid;
  gap: 0.3rem;
  min-width: 0;
}

.bark-status-grid span {
  font-size: 0.8125rem;
  color: var(--bot-muted, var(--management-secondary));
}

.bark-status-grid strong {
  font-size: 1.2rem;
  font-variant-numeric: tabular-nums;
}

.bark-status-note {
  margin: 1rem 0 0;
}

@media (max-width: 640px) {
  .bark-bot-row {
    flex-direction: column;
    align-items: flex-start;
  }

  .bark-status-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
