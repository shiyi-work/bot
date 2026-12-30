<script lang="ts" setup>
import type { BotDashboardSummary } from '#/api/bot-dashboard';

import { computed, onMounted, shallowRef, useId } from 'vue';
import { RouterLink } from 'vue-router';

import {
  ChevronRight,
  CircleAlert,
  Grid,
  MessageCircle,
  MessageSquareCode,
  MonitorSmartphone,
  Settings2,
  Users,
} from '@vben/icons';

import { Alert, Button } from 'ant-design-vue';

import { getBotDashboardSummaryApi } from '#/api/bot-dashboard';
import { useAuthStore } from '#/store';

import { formatTronBalance } from '../format-tron-balance';

const headingId = useId();
const auth = useAuthStore();
const telegramHeadingId = useId();
const tronHeadingId = useId();
const settingsHeadingId = useId();
const summary = shallowRef<BotDashboardSummary>();
const loading = shallowRef(false);
const loadError = shallowRef(false);
const introduction = computed(() =>
  auth.moduleEnabled('tron')
    ? '查看 Telegram 采集和 TRON 地址监控的统计快照。'
    : '查看 Telegram 采集的统计快照。',
);

const numberFormat = new Intl.NumberFormat('zh-CN');
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  dateStyle: 'medium',
  timeStyle: 'medium',
});

const snapshotTime = computed(() => {
  if (!summary.value) return '';
  const date = new Date(summary.value.generated_at);
  return Number.isNaN(date.valueOf()) ? '' : dateFormat.format(date);
});

const telegramMetrics = computed(() => [
  {
    canOpen: auth.can('directory.read'),
    count: summary.value?.telegram_users,
    icon: Users,
    label: '已记录用户',
    route: 'TelegramUsers',
  },
  {
    canOpen: auth.can('directory.read'),
    count: summary.value?.telegram_groups,
    icon: MessageCircle,
    label: '已记录群组',
    route: 'TelegramGroups',
  },
  {
    canOpen: auth.can('bots.read'),
    count: summary.value?.telegram_bots,
    icon: MessageSquareCode,
    label: '机器人',
    route: 'TelegramBots',
  },
]);

const runSettings = computed(() =>
  [
    {
      canOpen: auth.can('bots.read'),
      enabled: summary.value?.bot_enabled,
      available: true,
      icon: MessageSquareCode,
      label: 'Telegram 机器人',
      route: 'TelegramBots',
    },
    {
      canOpen: auth.can('settings.manage'),
      enabled: summary.value?.tron_monitor_enabled,
      available: auth.moduleEnabled('tron'),
      icon: Settings2,
      label: 'TRON 定时监控',
      route: 'TelegramBotSettings',
    },
  ].filter((item) => item.available),
);

const tronErrorShare = computed(() => {
  if (!summary.value?.active_tron_addresses) return 0;
  return summary.value.tron_errors / summary.value.active_tron_addresses;
});

const trxBalance = computed(() =>
  formatTronBalance(summary.value?.total_balance_sun),
);

function formatCount(count: number | undefined) {
  return count === undefined ? '—' : numberFormat.format(count);
}

function formatSetting(enabled: boolean | undefined) {
  if (enabled === undefined) return '未知';
  return enabled ? '配置已开启' : '配置已关闭';
}

async function loadSummary() {
  if (loading.value) return;
  loading.value = true;
  loadError.value = false;

  try {
    summary.value = await getBotDashboardSummaryApi();
  } catch {
    loadError.value = true;
  } finally {
    loading.value = false;
  }
}

onMounted(loadSummary);
</script>

<template>
  <section :aria-labelledby="headingId" class="overview">
    <div class="overview-content">
      <header class="overview-header">
        <div class="overview-title-group">
          <h1 :id="headingId" class="overview-title">运行总览</h1>
          <p class="overview-intro">{{ introduction }}</p>
        </div>
        <div class="overview-update">
          <p aria-live="polite" class="overview-timestamp">
            <span v-if="loading">正在读取统计</span>
            <template v-else-if="snapshotTime">
              统计时间
              <time :datetime="summary?.generated_at">{{ snapshotTime }}</time>
            </template>
          </p>
          <Button
            :loading="loading"
            class="overview-refresh"
            @click="loadSummary"
          >
            {{ loadError ? '重新加载' : '刷新数据' }}
          </Button>
        </div>
      </header>

      <Alert
        v-if="loadError"
        :message="
          summary
            ? '刷新失败，当前显示上次成功读取的统计。'
            : '无法读取运行统计。请重新加载。'
        "
        show-icon
        type="error"
      />

      <div :aria-busy="loading" class="overview-panels">
        <section
          :aria-labelledby="telegramHeadingId"
          class="overview-panel telegram-panel"
        >
          <header class="panel-heading">
            <div class="panel-icon"><MessageCircle aria-hidden="true" /></div>
            <h2 :id="telegramHeadingId" class="panel-title">Telegram 采集</h2>
          </header>
          <div class="telegram-metrics">
            <component
              v-for="metric in telegramMetrics"
              :key="metric.route"
              :is="metric.canOpen ? RouterLink : 'div'"
              :to="metric.canOpen ? { name: metric.route } : undefined"
              class="telegram-metric"
            >
              <span class="metric-label">
                <component :is="metric.icon" aria-hidden="true" />
                {{ metric.label }}
              </span>
              <span class="metric-bottom">
                <strong class="metric-number">{{
                  formatCount(metric.count)
                }}</strong>
                <ChevronRight v-if="metric.canOpen" aria-hidden="true" />
              </span>
            </component>
          </div>
          <RouterLink
            v-if="auth.can('accounts.manage') && auth.moduleEnabled('accounts')"
            :to="{ name: 'TelegramAccounts' }"
            class="panel-link"
          >
            <MonitorSmartphone aria-hidden="true" />
            管理 Telegram 账号
          </RouterLink>
        </section>

        <section
          v-if="auth.moduleEnabled('tron')"
          :aria-labelledby="tronHeadingId"
          class="overview-panel tron-panel"
        >
          <header class="panel-heading">
            <div class="panel-icon"><Grid aria-hidden="true" /></div>
            <h2 :id="tronHeadingId" class="panel-title">TRON 地址监控</h2>
          </header>
          <dl class="tron-stats">
            <div class="tron-balance">
              <dt class="metric-label">启用地址余额合计</dt>
              <dd class="balance-value">
                <strong class="metric-number">{{ trxBalance }}</strong>
                <span
                  v-if="summary && trxBalance !== '超出显示精度'"
                  class="balance-unit"
                >
                  TRX
                </span>
              </dd>
            </div>
            <div class="tron-counts">
              <div>
                <dt>启用地址</dt>
                <dd>{{ formatCount(summary?.active_tron_addresses) }}</dd>
              </div>
              <div
                :class="{ 'tron-has-errors': (summary?.tron_errors ?? 0) > 0 }"
              >
                <dt>检查异常</dt>
                <dd>{{ formatCount(summary?.tron_errors) }}</dd>
              </div>
            </div>
          </dl>
          <div
            v-if="summary?.active_tron_addresses"
            :style="{ '--error-share': `${tronErrorShare * 100}%` }"
            aria-hidden="true"
            class="tron-meter"
          ></div>
          <RouterLink
            v-if="auth.can('tron.read')"
            :to="{ name: 'TronAddresses', query: { tab: 'alerts' } }"
            class="panel-link"
          >
            查看链上变动提醒
            <ChevronRight aria-hidden="true" />
          </RouterLink>
        </section>
      </div>

      <section
        :aria-labelledby="settingsHeadingId"
        class="overview-panel overview-settings"
      >
        <header class="settings-heading">
          <h2 :id="settingsHeadingId" class="panel-title">运行配置</h2>
          <p class="settings-description">
            <CircleAlert aria-hidden="true" />
            <span>
              此处显示配置开关。
              <RouterLink
                v-if="auth.can('modules.manage') && auth.can('settings.manage')"
                class="text-primary mr-2 underline"
                to="/admin/modules"
              >
                在模块管理中查看进程状态
              </RouterLink>
              <template v-else>请联系管理员核对进程状态。</template>
              <RouterLink
                v-if="auth.can('settings.manage')"
                class="text-primary underline"
                to="/admin/settings"
              >
                打开运行设置
              </RouterLink>
            </span>
          </p>
        </header>
        <ul class="settings-list">
          <li v-for="setting in runSettings" :key="setting.route">
            <component
              :is="setting.canOpen ? RouterLink : 'div'"
              :to="setting.canOpen ? { name: setting.route } : undefined"
              class="settings-link"
            >
              <span class="setting-name">
                <component :is="setting.icon" aria-hidden="true" />
                {{ setting.label }}
              </span>
              <span class="setting-meta">
                <span
                  :class="{
                    'setting-enabled': setting.enabled,
                  }"
                  class="setting-status"
                >
                  {{ formatSetting(setting.enabled) }}
                </span>
                <ChevronRight v-if="setting.canOpen" aria-hidden="true" />
              </span>
            </component>
          </li>
        </ul>
      </section>
    </div>
  </section>
</template>

<style scoped>
.overview {
  --overview-canvas: var(--bot-canvas);
  --overview-surface: var(--bot-surface);
  --overview-border: var(--bot-border);
  --overview-text: var(--bot-ink);
  --overview-muted: var(--bot-muted);
  --overview-accent: var(--bot-accent);
  --overview-accent-surface: var(--bot-accent-surface);
  --overview-error: var(--bot-danger);
  --overview-error-track: color-mix(
    in srgb,
    var(--overview-error) 75%,
    var(--overview-surface)
  );

  min-height: 100%;
  padding: var(--bot-gutter, clamp(1.25rem, 3.35vw, 3.25rem));
  color: var(--overview-text);
  background: var(--overview-canvas);
}

.overview-content {
  display: grid;
  gap: 1.25rem;
  max-width: var(--bot-content-width, 84rem);
  margin-inline: auto;
  container-type: inline-size;
}

.overview-header {
  display: flex;
  flex-wrap: wrap;
  gap: 1rem 2rem;
  align-items: end;
  justify-content: space-between;
  padding-block: 0.75rem 1rem;
}

.overview-title {
  margin: 0;
  font-family: var(--bot-font, inherit);
  font-size: clamp(2.25rem, 5.1cqi, 4rem);
  font-weight: 650;
  line-height: 1.12;
}

.overview-intro {
  margin: 0.75rem 0 0;
  font-size: 0.9375rem;
  line-height: 1.5;
  color: var(--overview-muted);
}

.overview-update {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 0.875rem;
  align-items: center;
}

.overview-timestamp {
  margin: 0;
  font-size: 0.8125rem;
  font-variant-numeric: tabular-nums;
  color: var(--overview-muted);
}

.overview-timestamp time {
  margin-inline-start: 0.25rem;
}

.overview-refresh {
  min-height: 2.75rem;
  padding-inline: 1rem;
  font-weight: 600;
  color: var(--overview-accent);
  background: var(--overview-surface);
  border-color: var(--overview-border);
  box-shadow: none;
}

.overview-refresh:not(:disabled):hover {
  color: var(--overview-accent);
  background: var(--overview-accent-surface);
  border-color: var(--overview-accent);
}

.overview-panels {
  display: grid;
  grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
  gap: 1.25rem;
}

.overview-panels > :only-child {
  grid-column: 1 / -1;
}

.overview-panel {
  display: flex;
  flex-direction: column;
  gap: 1.25rem;
  min-width: 0;
  padding: clamp(1.125rem, 2.15cqi, 1.875rem);
  background: var(--overview-surface);
  border: 1px solid var(--overview-border);
  border-radius: 0.875rem;
}

.panel-heading {
  display: flex;
  gap: 0.75rem;
  align-items: center;
}

.panel-icon {
  display: grid;
  flex: none;
  place-items: center;
  width: 2.5rem;
  height: 2.5rem;
  color: var(--overview-accent);
  background: var(--overview-accent-surface);
  border-radius: 0.5rem;
}

.panel-icon svg {
  width: 1.125rem;
  height: 1.125rem;
}

.panel-title {
  margin: 0;
  font-size: 1.125rem;
  font-weight: 650;
  line-height: 1.45;
}

.telegram-metrics {
  display: grid;
  flex: 1;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  min-width: 0;
  border-block: 1px solid var(--overview-border);
}

.telegram-metric {
  display: flex;
  flex-direction: column;
  gap: 1.125rem;
  justify-content: space-between;
  min-width: 0;
  padding: 1.375rem 0.875rem 1.25rem;
  transition: background-color 150ms ease-out;
}

.telegram-metric + .telegram-metric {
  border-inline-start: 1px solid var(--overview-border);
}

.telegram-metric:hover,
.settings-link:hover {
  background: var(--overview-accent-surface);
}

.metric-label,
.metric-bottom,
.panel-link {
  display: flex;
  gap: 0.375rem;
  align-items: center;
}

.metric-label {
  font-size: 0.875rem;
  line-height: 1.5;
  color: var(--overview-muted);
}

.metric-label svg,
.metric-bottom svg,
.panel-link svg,
.setting-name svg,
.setting-meta svg {
  flex: none;
  width: 1rem;
  height: 1rem;
  color: var(--overview-accent);
}

.metric-bottom {
  flex-wrap: wrap;
  justify-content: space-between;
  min-width: 0;
}

.metric-number {
  font-family: var(--bot-font, inherit);
  font-size: clamp(1.5rem, 3.55cqi, 3.125rem);
  font-weight: 550;
  font-variant-numeric: tabular-nums;
  line-height: 1.08;
  color: var(--overview-text);
  overflow-wrap: anywhere;
}

.panel-link {
  align-self: start;
  min-height: 2.75rem;
  margin-block: -0.375rem;
  font-size: 0.875rem;
  font-weight: 600;
  color: var(--overview-accent);
}

.panel-link:hover {
  color: var(--overview-accent);
  text-decoration: underline;
  text-underline-offset: 0.2em;
}

.tron-stats {
  display: grid;
  gap: 1rem;
  margin: 0;
}

.tron-stats dd {
  margin: 0;
}

.tron-balance {
  display: grid;
  gap: 0.375rem;
}

.balance-value {
  display: flex;
  flex-wrap: wrap;
  gap: 0.375rem 0.625rem;
  align-items: baseline;
  min-width: 0;
}

.balance-unit {
  font-size: 0.8125rem;
  font-weight: 600;
  color: var(--overview-muted);
}

.tron-counts {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem 1.25rem;
  color: var(--overview-muted);
}

.tron-counts > div {
  display: flex;
  gap: 0.5rem;
  align-items: baseline;
  font-size: 0.875rem;
}

.tron-counts dd {
  font-weight: 650;
  font-variant-numeric: tabular-nums;
  color: var(--overview-text);
}

.tron-has-errors dd {
  color: var(--overview-error);
}

.tron-meter {
  height: 0.375rem;
  background: linear-gradient(
    to right,
    var(--overview-error-track) 0 var(--error-share),
    var(--overview-accent-surface) var(--error-share) 100%
  );
  border: 1px solid var(--overview-border);
  border-radius: 999px;
}

.tron-panel .panel-link {
  margin-block-start: auto;
}

.overview-settings {
  gap: 0.75rem;
}

.settings-heading {
  display: flex;
  flex-wrap: wrap;
  gap: 0.375rem 1rem;
  align-items: center;
  justify-content: space-between;
}

.settings-description {
  display: flex;
  gap: 0.375rem;
  align-items: center;
  margin: 0;
  font-size: 0.8125rem;
  line-height: 1.5;
  color: var(--overview-muted);
}

.settings-description svg {
  flex: none;
  width: 0.9375rem;
  height: 0.9375rem;
}

.settings-list {
  padding: 0;
  margin: 0;
  list-style: none;
}

.settings-link {
  display: flex;
  flex-wrap: wrap;
  gap: 0.375rem 0.75rem;
  align-items: center;
  justify-content: space-between;
  min-height: 2.875rem;
  padding: 0.375rem 0.5rem;
  color: var(--overview-text);
  border-block-start: 1px solid var(--overview-border);
  transition: background-color 150ms ease-out;
}

.settings-link:hover {
  color: var(--overview-text);
}

.setting-name,
.setting-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  align-items: center;
}

.setting-status {
  display: inline-flex;
  gap: 0.375rem;
  align-items: center;
  font-size: 0.8125rem;
  color: var(--overview-muted);
}

.setting-status::before {
  width: 0.4375rem;
  height: 0.4375rem;
  content: '';
  border: 1px solid currentcolor;
  border-radius: 50%;
}

.setting-enabled {
  color: var(--overview-accent);
}

.setting-enabled::before {
  background: currentcolor;
}

.overview :is(a, button):focus-visible {
  outline: 2px solid var(--overview-accent);
  outline-offset: 3px;
}

@container (max-width: 52rem) {
  .overview-panels {
    grid-template-columns: minmax(0, 1fr);
  }
}

@container (max-width: 26rem) {
  .telegram-metrics {
    grid-template-columns: minmax(0, 1fr);
  }

  .telegram-metric {
    flex-flow: row wrap;
    align-items: center;
    padding: 0.875rem 0.25rem;
  }

  .telegram-metric + .telegram-metric {
    border-block-start: 1px solid var(--overview-border);
    border-inline-start: 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .telegram-metric,
  .settings-link {
    transition: none;
  }
}
</style>
