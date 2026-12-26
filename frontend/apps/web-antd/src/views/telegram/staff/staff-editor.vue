<script lang="ts" setup>
import type { FormInstance } from 'ant-design-vue';

import type { StaffMember, StaffPayload, StaffRole } from '#/api/staff';

import { computed, onBeforeUnmount, reactive, shallowRef } from 'vue';

import {
  Alert,
  Checkbox,
  Form,
  FormItem,
  Input,
  Modal,
  Select,
  SelectOption,
  message,
} from 'ant-design-vue';

import { botApiErrorMessage } from '#/api/bot-api-error';
import { createStaffApi, STAFF_ROLES, updateStaffApi } from '#/api/staff';

const props = defineProps<{
  canAuthorize: boolean;
  member: null | StaffMember;
}>();
const emit = defineEmits<{
  cancel: [];
  saved: [createdUsername?: string];
}>();

const original = props.member;
const formRef = shallowRef<FormInstance>();
const saving = shallowRef(false);
const error = shallowRef('');
let active = true;
const form = reactive({
  username: original?.username ?? '',
  name: original?.name ?? '',
  email: original?.email ?? '',
  password: '',
  roles: [...(original?.roles ?? [])] as StaffRole[],
  resolve: original?.can_resolve_subscriptions === true,
});
const showAuthorization = computed(
  () =>
    props.canAuthorize &&
    !original?.is_superuser &&
    (!original || typeof original.can_resolve_subscriptions === 'boolean'),
);
const authorizationChanged = computed(
  () =>
    showAuthorization.value &&
    form.resolve !== (original?.can_resolve_subscriptions === true),
);
const saveLabel = computed(() => {
  if (!authorizationChanged.value) return '保存';
  return form.resolve ? '保存并授权' : '保存并撤销授权';
});

function changes(): Partial<StaffPayload> {
  // 只提交主动修改的字段，避免改密时用旧的角色或资金权限覆盖另一名管理员的操作。
  const data: Partial<StaffPayload> = {};
  if (form.name !== original?.name) data.name = form.name;
  if (form.email !== original?.email) data.email = form.email;
  if (form.password) data.password = form.password;
  if (
    !original ||
    form.roles.length !== original.roles.length ||
    form.roles.some((role) => !original.roles.includes(role))
  ) {
    data.roles = [...form.roles];
  }
  if (authorizationChanged.value) data.can_resolve_subscriptions = form.resolve;
  return data;
}

async function save() {
  if (!formRef.value || saving.value) return;
  saving.value = true;
  error.value = '';
  try {
    await formRef.value.validate();
  } catch {
    saving.value = false;
    return;
  }
  if (!active) return;
  try {
    const data = changes();
    if (original && Object.keys(data).length === 0) {
      emit('cancel');
      return;
    }
    const saved = original
      ? await updateStaffApi(original.id, data)
      : await createStaffApi({ ...data, username: form.username.trim() });
    if (!active) return;
    if (
      data.can_resolve_subscriptions !== undefined &&
      saved.can_resolve_subscriptions !== data.can_resolve_subscriptions
    ) {
      message.warning('未能确认资金权限变更，请刷新列表核对后再操作。');
    } else {
      message.success(original ? '员工信息已保存。' : '员工已创建。');
    }
    emit('saved', original ? undefined : saved.username);
  } catch (cause) {
    error.value = botApiErrorMessage(cause, '保存员工失败，请核对后重试。');
  } finally {
    saving.value = false;
  }
}

onBeforeUnmount(() => {
  active = false;
  form.password = '';
});
</script>

<template>
  <Modal
    open
    :title="original ? '编辑员工' : '新增员工'"
    :ok-text="saveLabel"
    :confirm-loading="saving"
    :cancel-button-props="{ disabled: saving }"
    :closable="!saving"
    :keyboard="!saving"
    :mask-closable="false"
    @cancel="emit('cancel')"
    @ok="save"
  >
    <Alert v-if="error" class="mb-3" type="error" show-icon :message="error" />
    <Form ref="formRef" :model="form" layout="vertical" :disabled="saving">
      <FormItem
        label="用户名"
        name="username"
        :rules="[
          { required: true, whitespace: true, message: '请输入用户名。' },
        ]"
      >
        <Input
          v-model:value="form.username"
          :disabled="Boolean(original)"
          autocomplete="off"
        />
      </FormItem>
      <FormItem label="姓名" name="name">
        <Input v-model:value="form.name" />
      </FormItem>
      <FormItem label="邮箱" name="email">
        <Input v-model:value="form.email" />
      </FormItem>
      <FormItem
        label="密码"
        name="password"
        :rules="[
          { required: !original, min: 10, message: '新密码至少 10 位。' },
        ]"
      >
        <Input.Password
          v-model:value="form.password"
          :placeholder="original ? '留空则保持原密码' : '至少 10 位'"
          autocomplete="new-password"
        />
      </FormItem>
      <FormItem label="角色" name="roles">
        <Select
          v-model:value="form.roles"
          mode="multiple"
          allow-clear
          placeholder="请选择角色"
        >
          <SelectOption v-for="role in STAFF_ROLES" :key="role" :value="role">
            {{ role }}
          </SelectOption>
        </Select>
      </FormItem>
      <FormItem v-if="showAuthorization" name="resolve" class="mb-0">
        <Checkbox
          v-model:checked="form.resolve"
          :disabled="
            original?.is_active === false && !original.can_resolve_subscriptions
          "
        >
          允许处理外部订阅订单的冻结款
        </Checkbox>
        <p class="mt-1 text-sm text-muted-foreground">
          适用于所有现有和新增机器人。仅限转人工的外部订阅订单，核实开通后可结算冻结款，确认不会开通后可解冻。
        </p>
        <p v-if="original?.is_active === false" class="mt-1 text-sm">
          员工已停用，只能撤销已有授权。
        </p>
      </FormItem>
    </Form>
  </Modal>
</template>
