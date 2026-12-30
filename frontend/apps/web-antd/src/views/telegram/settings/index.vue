<script lang="ts" setup>
import type { FormItemProps } from 'ant-design-vue';

import type { BotSettings, BotSettingsUpdate } from '#/api/bot-settings';

import { computed, onMounted, reactive, ref, shallowRef } from 'vue';

import { KeyRound, Settings2 } from '@vben/icons';

import {
  Alert,
  Button,
  Card,
  Form,
  FormItem,
  Input,
  InputNumber,
  Switch,
} from 'ant-design-vue';

import { getBotSettingsApi, updateBotSettingsApi } from '#/api/bot-settings';
import { useAuthStore } from '#/store';

import { changedFields } from '../changed-fields';
import ManagementPage from '../components/management-page.vue';
import NetworkOptions from './NetworkOptions.vue';
import RuntimeConnections from './runtime-connections.vue';
import SettingsSave from './settings-save.vue';

interface BotSettingsForm extends BotSettings {
  telegram_api_hash: string;
  tron_api_key_append: string;
}

const defaultThresholds = {
  tron_default_bandwidth_threshold: '1',
  tron_default_energy_threshold: '1',
};
const thresholdFields = Object.keys(defaultThresholds) as Array<
  keyof typeof defaultThresholds
>;
const maxThreshold = '9223372036854775807';
const thresholdRules: FormItemProps['rules'] = [
  { required: true, message: '请输入默认阈值' },
  {
    validator: async (_rule, value: string) => {
      if (!value) return;
      if (
        !/^(?:0|[1-9]\d{0,18})$/u.test(value) ||
        (value.length === maxThreshold.length && value > maxThreshold)
      ) {
        throw new Error(`请输入 0 至 ${maxThreshold} 之间的整数，不要加前导零`);
      }
    },
  },
];

type Section = 'telegram' | 'tron';

const auth = useAuthStore();
const scanStatusHint = computed(() =>
  auth.can('modules.manage') && auth.can('settings.manage')
    ? '扫块任务状态可在模块管理中查看。'
    : '请联系管理员核对扫块任务状态。',
);
const loading = ref(false);
const savedId = ref('');
const savedTron = shallowRef<ReturnType<typeof tronSettings>>();
const loaded = computed(() => Boolean(savedTron.value));
const loadError = ref(false);
const supportsThresholds = ref(false);
const status = reactive<
  Partial<Record<Section, 'error' | 'saved' | 'saving' | 'thresholdMismatch'>>
>({});
const telegramApiHashDirty = shallowRef(false);
const form = reactive<BotSettingsForm>({
  ...defaultThresholds,
  telegram_api_hash_configured: false,
  telegram_api_hash_preview: '',
  telegram_api_hash: '',
  telegram_api_id: '',
  tron_api_key_append: '',
  tron_api_key_configured: false,
  tron_api_key_preview: '',
  tron_api_key_previews: [],
  tron_api_key_source: null,
  tron_api_url: 'https://api.trongrid.io',
  tron_monitor_enabled: false,
  tron_poll_interval: 30,
  updated_at: null,
});
const apiKeyStatus = computed(() => {
  if (form.tron_api_key_source === 'environment') {
    return '来自环境变量的 TRON API Key';
  }
  if (form.tron_api_key_source === 'stored') {
    return '已保存的 TRON API Key';
  }
  return '未配置 TRON API Key';
});
const telegramApiHashInput = computed({
  get: () => form.telegram_api_hash ?? '',
  set: (value: string) => {
    form.telegram_api_hash = value;
    telegramApiHashDirty.value = true;
  },
});

function tronSettings(settings: BotSettings) {
  return {
    tron_api_url: settings.tron_api_url.trim().replace(/\/+$/, ''),
    tron_default_bandwidth_threshold: settings.tron_default_bandwidth_threshold,
    tron_default_energy_threshold: settings.tron_default_energy_threshold,
    tron_monitor_enabled: settings.tron_monitor_enabled,
    tron_poll_interval: settings.tron_poll_interval,
  };
}

// PATCH 会返回全部设置。只回填提交的卡片，保留其他卡片的输入和对比基准。
function applySettings(section: Section, settings: BotSettings) {
  if (section === 'telegram') {
    savedId.value = settings.telegram_api_id.trim();
    form.telegram_api_id = savedId.value;
    form.telegram_api_hash_configured = settings.telegram_api_hash_configured;
    form.telegram_api_hash_preview = settings.telegram_api_hash_preview;
    form.telegram_api_hash = '';
    telegramApiHashDirty.value = false;
    return;
  }
  supportsThresholds.value = thresholdFields.every(
    (field) => typeof settings[field] === 'string',
  );
  const current = tronSettings({ ...defaultThresholds, ...settings });
  Object.assign(form, current, {
    tron_api_key_append: '',
    tron_api_key_configured: settings.tron_api_key_configured,
    tron_api_key_preview: settings.tron_api_key_preview,
    tron_api_key_previews: settings.tron_api_key_previews,
    tron_api_key_source: settings.tron_api_key_source,
  });
  savedTron.value = current;
}

const telegramChanges = computed<BotSettingsUpdate>(() => {
  const payload: BotSettingsUpdate = {};
  const id = form.telegram_api_id.trim();
  if (id !== savedId.value) payload.telegram_api_id = id;
  if (telegramApiHashDirty.value)
    payload.telegram_api_hash = form.telegram_api_hash;
  return payload;
});
const tronChanges = computed<BotSettingsUpdate>(() => {
  if (!savedTron.value) return {};
  const payload: BotSettingsUpdate = changedFields(
    savedTron.value,
    tronSettings(form),
  );
  const newApiKeys = form.tron_api_key_append.trim();
  if (newApiKeys) payload.tron_api_key_append = newApiKeys;
  return payload;
});
const changes = { telegram: telegramChanges, tron: tronChanges };

async function loadSettings() {
  if (loading.value || loaded.value) return;
  loading.value = true;
  loadError.value = false;
  try {
    const settings = await getBotSettingsApi();
    applySettings('telegram', settings);
    applySettings('tron', settings);
  } catch {
    loadError.value = true;
  } finally {
    loading.value = false;
  }
}

async function saveSettings(section: Section) {
  const payload = changes[section].value;
  if (
    !loaded.value ||
    loading.value ||
    status[section] === 'saving' ||
    Object.keys(payload).length === 0
  )
    return;
  status[section] = 'saving';
  try {
    const updated = await updateBotSettingsApi(payload);
    applySettings(section, updated);
    status[section] = thresholdFields.some(
      (field) =>
        payload[field] !== undefined && updated[field] !== payload[field],
    )
      ? 'thresholdMismatch'
      : 'saved';
  } catch {
    status[section] = 'error';
  }
}

onMounted(loadSettings);
</script>

<template>
  <ManagementPage
    description="管理 Telegram 凭据、TRON 只读监控、数据库连接及通知参数"
    title="运行设置"
  >
    <Alert
      v-if="loadError"
      class="mb-4"
      message="无法加载运行设置，请重试。"
      show-icon
      type="error"
    >
      <template #action>
        <Button :disabled="loading" @click="loadSettings">重试</Button>
      </template>
    </Alert>
    <div class="settings-sections">
      <Card :loading="loading" class="settings-section">
        <template #title>
          <div class="settings-section-heading">
            <span class="settings-section-icon">
              <KeyRound :size="19" aria-hidden="true" />
            </span>
            <div>
              <h2>Telegram API</h2>
              <p>用户账号登录凭据</p>
            </div>
          </div>
        </template>
        <Form
          :disabled="!loaded || loading || status.telegram === 'saving'"
          :model="form"
          layout="vertical"
          @finish="saveSettings('telegram')"
        >
          <FormItem
            label="Telegram API ID"
            name="telegram_api_id"
            :rules="[
              {
                pattern: /^[1-9]\d*$/,
                message: 'API ID 必须是正整数，留空时使用环境变量',
              },
            ]"
          >
            <Input
              v-model:value="form.telegram_api_id"
              inputmode="numeric"
              placeholder="留空时使用 TELEGRAM_API_ID"
            />
          </FormItem>
          <FormItem label="Telegram API Hash" name="telegram_api_hash">
            <template #extra>
              {{ form.telegram_api_hash_preview || '未配置 API Hash' }}
            </template>
            <Input.Password
              v-model:value="telegramApiHashInput"
              :visibility-toggle="false"
              autocomplete="new-password"
              placeholder="仅写入；留空且未修改时保留现有配置"
            />
          </FormItem>
          <p class="settings-note">
            凭据用于个人账号登录和会话检查。私聊监听还需本人授权。
          </p>
          <SettingsSave
            v-if="loaded"
            label="保存 Telegram API 设置"
            :dirty="Object.keys(telegramChanges).length > 0"
            :status="status.telegram"
          />
        </Form>
      </Card>

      <Card :loading="loading" class="settings-section">
        <template #title>
          <div class="settings-section-heading">
            <span class="settings-section-icon">
              <Settings2 :size="19" aria-hidden="true" />
            </span>
            <div>
              <h2>TRON 监控</h2>
              <p>定时资源采样、阈值与数据来源</p>
            </div>
          </div>
        </template>
        <Form
          :disabled="!loaded || loading || status.tron === 'saving'"
          :model="form"
          layout="vertical"
          @finish="saveSettings('tron')"
        >
          <div class="settings-monitor-controls">
            <FormItem
              class="settings-monitor-toggle"
              label="启用 TRON 地址监控"
              name="tron_monitor_enabled"
              :extra="`仅控制定时资源采样。${scanStatusHint}`"
            >
              <Switch
                v-model:checked="form.tron_monitor_enabled"
                aria-label="启用 TRON 地址监控"
              />
            </FormItem>
            <FormItem label="地址轮询间隔（秒）" name="tron_poll_interval">
              <InputNumber
                v-model:value="form.tron_poll_interval"
                :disabled="
                  !form.tron_monitor_enabled || status.tron === 'saving'
                "
                :min="5"
                :max="3600"
                :step="5"
                aria-label="地址轮询间隔（秒）"
                class="settings-interval"
              />
            </FormItem>
            <FormItem
              label="默认能量阈值"
              name="tron_default_energy_threshold"
              :rules="thresholdRules"
            >
              <Input
                v-model:value="form.tron_default_energy_threshold"
                :disabled="
                  !supportsThresholds || loading || status.tron === 'saving'
                "
                inputmode="numeric"
              />
            </FormItem>
            <FormItem
              label="默认带宽阈值"
              name="tron_default_bandwidth_threshold"
              :rules="thresholdRules"
            >
              <Input
                v-model:value="form.tron_default_bandwidth_threshold"
                :disabled="
                  !supportsThresholds || loading || status.tron === 'saving'
                "
                inputmode="numeric"
              />
            </FormItem>
            <p
              v-if="loaded && !supportsThresholds"
              class="settings-threshold-help"
            >
              当前后端尚不支持默认资源阈值。请完成数据库迁移并重启新版后端，再刷新页面。
            </p>
            <p v-else class="settings-threshold-help">
              默认阈值仅用于新建地址订阅，不会覆盖已有订阅或用户自定义的阈值。可用量增减达到对应阈值时提醒，设为
              0 时任何非零变化都会触发提醒。
            </p>
          </div>
          <FormItem
            label="TRON API 地址"
            name="tron_api_url"
            :rules="[
              { required: true, message: '请输入 TRON API 地址' },
              { type: 'url', message: '请输入完整的 http 或 https 地址' },
            ]"
          >
            <Input
              v-model:value="form.tron_api_url"
              placeholder="https://api.trongrid.io"
            />
          </FormItem>
          <div v-if="loaded" class="settings-key-previews">
            <p class="settings-key-caption">{{ apiKeyStatus }}</p>
            <ul
              v-if="form.tron_api_key_previews.length > 0"
              class="settings-key-list"
            >
              <li
                v-for="(preview, index) in form.tron_api_key_previews"
                :key="`${preview}-${index}`"
              >
                <code>{{ preview }}</code>
              </li>
            </ul>
            <p
              v-if="form.tron_api_key_source === 'environment'"
              class="settings-key-caption"
            >
              首次保存新密钥后，监控将使用页面保存的密钥。
            </p>
          </div>
          <FormItem label="新增 TRON API Key" name="tron_api_key_append">
            <template #extra> 数据库以明文保存，请保护数据库和备份。 </template>
            <Input.TextArea
              v-model:value="form.tron_api_key_append"
              :auto-size="{ minRows: 3, maxRows: 6 }"
              placeholder="可选；多个 Key 请每行一个，或用逗号/分号分隔"
              spellcheck="false"
            />
          </FormItem>
          <SettingsSave
            v-if="loaded"
            label="保存 TRON 监控设置"
            :dirty="Object.keys(tronChanges).length > 0"
            :status="status.tron"
          />
        </Form>
      </Card>
    </div>
    <RuntimeConnections />
    <NetworkOptions />
  </ManagementPage>
</template>

<style scoped>
.settings-sections {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: clamp(0.75rem, 2vw, 1.4rem);
  align-items: start;
}

.settings-section-heading {
  display: flex;
  gap: 0.8rem;
  align-items: center;
}

.settings-section-heading h2 {
  margin: 0;
  font-size: 1rem;
  font-weight: 650;
  color: var(--bot-ink, inherit);
}

.settings-section-heading p {
  margin: 0.2rem 0 0;
  font-size: 0.8125rem;
  font-weight: 400;
  color: var(--bot-muted, var(--management-secondary));
}

.settings-section-icon {
  display: grid;
  flex: 0 0 2.35rem;
  place-items: center;
  width: 2.35rem;
  height: 2.35rem;
  color: var(--bot-accent, var(--management-focus));
  background: var(--bot-canvas, var(--management-canvas));
  border: 1px solid var(--bot-border, var(--management-divider));
  border-radius: 0.45rem;
}

.settings-section :deep(.ant-form-item) {
  margin-block-end: 1rem;
}

.settings-section :deep(.ant-form-item-extra) {
  margin-block-start: 0.36rem;
  color: var(--bot-muted, var(--management-secondary));
  overflow-wrap: anywhere;
}

.settings-key-previews {
  display: grid;
  gap: 0.36rem;
  margin-block-end: 0.8rem;
}

.settings-key-caption {
  margin: 0;
  color: var(--bot-muted, var(--management-secondary));
}

.settings-key-list {
  padding: 0.45rem 0.75rem;
  margin: 0;
  overflow-wrap: anywhere;
  list-style: disc inside;
  background: var(--bot-canvas, var(--management-canvas));
  border: 1px solid var(--bot-border, var(--management-divider));
  border-radius: 0.45rem;
}

.settings-note {
  padding: 0.8rem;
  margin: 0;
  font-size: 0.8125rem;
  line-height: 1.65;
  color: var(--bot-muted, var(--management-secondary));
  overflow-wrap: anywhere;
  background: var(--bot-canvas, var(--management-canvas));
  border: 1px solid var(--bot-border, var(--management-divider));
  border-radius: 0.45rem;
}

.settings-monitor-controls {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0.8rem;
  padding-block-end: 0.9rem;
  margin-block-end: 1rem;
  border-block-end: 1px solid var(--bot-border, var(--management-divider));
}

.settings-monitor-controls :deep(.ant-form-item) {
  margin-block-end: 0;
}

.settings-threshold-help {
  grid-column: 1 / -1;
  margin: 0;
  color: var(--bot-muted, var(--management-secondary));
}

.settings-interval {
  width: 100%;
}

@container (max-width: 22rem) {
  .settings-monitor-controls {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
