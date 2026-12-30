<script setup lang="ts">
import type { TronAddress } from '#/api/tron';
import type { CreateFreezeBroadcast, FreezeSettings } from '#/api/tron-freeze';

import { computed, onBeforeUnmount, shallowRef } from 'vue';

import { Alert, Button, Card, Modal, Select, Table, Tag } from 'ant-design-vue';

import { getTronAddressesApi } from '#/api/tron';

import EntitySelect from '../entity-select.vue';
import { useEntityOptions } from '../use-entity-options';

const props = defineProps<{
  canInspectRuntime: boolean;
  dirty: boolean;
  disabled: boolean;
  settings: FreezeSettings;
}>();
const emit = defineEmits<{
  add: [payload: CreateFreezeBroadcast];
  remove: [id: number];
}>();
const addresses = useEntityOptions<TronAddress>({
  label: (item) => (item.enabled ? item.address : undefined),
  list: (params) => getTronAddressesApi({ ...params, enabled: true }),
});
const { hasMore, listLoading, options, selected } = addresses;
const groupId = shallowRef<number>();
const group = computed(() =>
  props.settings.groups.find((item) => item.id === groupId.value),
);
const groupOptions = computed(() =>
  props.settings.groups.map((item) => ({
    label: `${item.bot_name} → ${item.title || '未命名群组'} (${item.chat_id})`,
    value: item.id,
  })),
);
const duplicate = computed(() =>
  props.settings.broadcasts.some(
    (item) =>
      item.address_id === selected.value?.value &&
      item.group_id === groupId.value,
  ),
);
const columns = [
  { title: '监听地址', key: 'address', width: 300 },
  { title: '发送机器人', dataIndex: 'bot_name', width: 160 },
  { title: '目标群组', key: 'group', width: 220 },
  { title: '操作', key: 'actions', width: 85, fixed: 'right' as const },
];
const confirmation = shallowRef<
  (
    | { action: 'add'; payload: CreateFreezeBroadcast }
    | { action: 'remove'; id: number }
  ) & {
    address: string;
    bot_name: string;
    chat_id: string;
    title: string;
  }
>();

function add() {
  const target = group.value;
  const address = selected.value;
  if (props.disabled || !target || !address || duplicate.value) return;
  // 再次确认和提交使用同一份地址与群身份，防止选项刷新后误发。
  confirmation.value = {
    ...target,
    action: 'add',
    address: address.label,
    payload: {
      address: address.label,
      address_id: address.value,
      chat_id: target.chat_id,
      group_id: target.id,
      version: props.settings.version,
    },
  };
}
function remove(id: number) {
  const item = props.settings.broadcasts.find((row) => row.id === id);
  if (item && !props.disabled)
    confirmation.value = { ...item, action: 'remove' };
}
function confirm() {
  const value = confirmation.value;
  if (!value || props.disabled) return;
  confirmation.value = undefined;
  if (value.action === 'add') emit('add', value.payload);
  else emit('remove', value.id);
}
onBeforeUnmount(addresses.reset);
</script>

<template>
  <Card title="冻结提醒群播">
    <template #extra>
      <Tag :color="settings.broadcast_available ? 'success' : 'warning'">
        {{ settings.broadcast_available ? '轮询模块已启用' : '轮询模块不可用' }}
      </Tag>
    </template>
    <p class="hint">
      仅向绑定的群发送指定地址的冻结提醒。群成员可见地址和 USDT、TRX
      余额，私聊备注不会公开。绑定前请确认机器人令牌可用且与当前机器人身份一致。
    </p>
    <p v-if="!settings.broadcast_available" class="hint">
      {{
        canInspectRuntime ? '请在模块管理中' : '请联系管理员'
      }}核对机器人轮询与投递，并确认 TRON 通知投递进程已运行。
    </p>
    <p v-if="groupOptions.length === 0" class="hint">
      暂无可选群组，请确认机器人已启用且收到过目标群的消息。
    </p>
    <Alert
      v-if="dirty"
      class="mt-3"
      type="info"
      message="请先保存或取消来源修改，再管理群播。"
    />
    <div class="broadcast-form">
      <EntitySelect
        :allow-clear="true"
        :disabled="disabled"
        :has-more="hasMore"
        :loading="listLoading"
        :options="options"
        placeholder="搜索已启用的监控地址"
        :value="selected?.value"
        @load-more="addresses.loadMore"
        @search="addresses.search"
        @select="addresses.select"
      />
      <Select
        v-model:value="groupId"
        allow-clear
        show-search
        option-filter-prop="label"
        :options="groupOptions"
        :disabled="disabled"
        aria-label="发送机器人和目标群组"
        placeholder="选择发送机器人和目标群组"
      />
      <Button
        type="primary"
        :disabled="disabled || !group || !selected || duplicate"
        @click="add"
      >
        {{ duplicate ? '已绑定' : '添加群播' }}
      </Button>
    </div>
    <Table
      :columns="columns"
      :data-source="settings.broadcasts"
      :pagination="settings.broadcasts.length > 10 ? { pageSize: 10 } : false"
      :locale="{ emptyText: '尚未绑定群组' }"
      :scroll="{ x: 765 }"
      aria-label="冻结提醒群播绑定"
      row-key="id"
      size="small"
    >
      <template #bodyCell="{ column, record }">
        <code v-if="column.key === 'address'">{{ record.address }}</code>
        <template v-else-if="column.key === 'group'">
          <div>{{ record.title || '未命名群组' }}</div>
          <code class="hint">{{ record.chat_id }}</code>
        </template>
        <Button
          v-else-if="column.key === 'actions'"
          type="link"
          danger
          :disabled="disabled"
          @click="remove(record.id)"
        >
          移除
        </Button>
      </template>
    </Table>
    <Modal
      v-if="confirmation"
      open
      :title="confirmation.action === 'add' ? '确认开启群播' : '确认移除群播'"
      :ok-text="confirmation.action === 'add' ? '确认绑定' : '确认移除'"
      :ok-button-props="{ danger: confirmation.action === 'remove', disabled }"
      @cancel="confirmation = undefined"
      @ok="confirm"
    >
      <p>
        {{ confirmation.bot_name }} →
        {{ confirmation.title || '未命名群组' }} ({{ confirmation.chat_id }})
      </p>
      <code>{{ confirmation.address }}</code>
      <p v-if="confirmation.action === 'add'" class="mt-3">
        群成员将看到该地址及其 USDT、TRX 余额，消息不包含私聊备注。
      </p>
      <p v-else class="mt-3">
        将停止向该群发送此地址的新提醒，已发出的消息不会撤回。
      </p>
    </Modal>
  </Card>
</template>

<style scoped>
.hint {
  margin: 0;
  font-size: 0.8125rem;
  line-height: 1.75;
  color: var(--management-secondary);
  overflow-wrap: anywhere;
}

.broadcast-form {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
  gap: 0.75rem;
  margin-block: 1rem 1.25rem;
}

@container (max-width: 48rem) {
  .broadcast-form {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
