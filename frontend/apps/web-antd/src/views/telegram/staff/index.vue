<script lang="ts" setup>
import type { TableColumnsType, TablePaginationConfig } from 'ant-design-vue';

import type { StaffListMetadata, StaffMember } from '#/api/staff';

import { computed, onActivated, onDeactivated, shallowRef, watch } from 'vue';
import { RouterLink } from 'vue-router';

import { LOGIN_PATH } from '@vben/constants';

import {
  Alert,
  Button,
  Card,
  Popconfirm,
  Space,
  Table,
  Tag,
  message,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { deactivateStaffApi, getStaffApi } from '#/api/staff';
import { useAuthStore } from '#/store';

import ListSearchToolbar from '../components/list-search-toolbar.vue';
import ManagementPage from '../components/management-page.vue';
import { useLatestList } from '../use-latest-list';
import StaffEditor from './staff-editor.vue';

const auth = useAuthStore();
const allowed = computed(() => auth.can('staff.manage'));
const localAccess = computed(() => auth.session?.local_access === true);
const namedAdmin = computed(() =>
  Boolean(
    allowed.value &&
    auth.session?.authenticated &&
    !localAccess.value &&
    auth.session.user?.id &&
    auth.session.user.username.trim(),
  ),
);
const keyword = shallowRef('');
const applied = shallowRef('');
const editing = shallowRef<null | StaffMember>();
const deactivating = shallowRef<number>();
const columns: TableColumnsType<StaffMember> = [
  { title: '用户名', dataIndex: 'username', key: 'username', width: 170 },
  { title: '姓名', dataIndex: 'name', key: 'name', width: 120 },
  { title: '角色', dataIndex: 'roles', key: 'roles', width: 270 },
  { title: '订阅资金处理', key: 'funds', width: 170 },
  { title: '状态', dataIndex: 'is_active', key: 'is_active', width: 90 },
  { title: '操作', key: 'action', fixed: 'right', width: 150 },
];

const { clear, failure, items, load, loading, pagination, summary } =
  useLatestList<StaffMember, StaffListMetadata>(
    async (page) => {
      const { has_active_superuser, can_manage_subscription_grants, ...data } =
        await getStaffApi({
          ...page,
          search: applied.value || undefined,
        });
      return {
        ...data,
        summary: { has_active_superuser, can_manage_subscription_grants },
      };
    },
    {
      isInvalidPage: (error) =>
        error instanceof BotApiError && error.status === 404,
    },
  );
const hasActiveSuperuser = computed(() => summary.value?.has_active_superuser);
const canAuthorize = computed(
  () =>
    namedAdmin.value &&
    auth.can('commerce.subscriptions.resolve') &&
    summary.value?.can_manage_subscription_grants === true,
);

function readOnly(member: StaffMember) {
  return (
    member.is_debug_operator === true ||
    (member.is_superuser && !namedAdmin.value) ||
    (member.can_resolve_subscriptions === true && !canAuthorize.value)
  );
}

function refresh() {
  if (allowed.value) return load();
}

function search() {
  applied.value = keyword.value.trim();
  pagination.page = 1;
  clear();
  return refresh();
}

function reset() {
  keyword.value = '';
  return search();
}

function changePage(next: TablePaginationConfig) {
  const size = next.pageSize ?? pagination.pageSize;
  pagination.page = size === pagination.pageSize ? (next.current ?? 1) : 1;
  pagination.pageSize = size;
  void refresh();
}

function afterSave(createdUsername?: string) {
  editing.value = undefined;
  if (createdUsername) {
    keyword.value = createdUsername;
    void search();
  } else {
    void refresh();
  }
}

async function deactivate(member: StaffMember) {
  if (
    !allowed.value ||
    readOnly(member) ||
    member.is_superuser ||
    !member.is_active ||
    deactivating.value !== undefined
  )
    return;
  deactivating.value = member.id;
  try {
    await deactivateStaffApi(member.id);
    if (deactivating.value !== member.id) return;
    message.success('员工已停用。');
    await refresh();
  } catch (cause) {
    if (deactivating.value === member.id) {
      message.error(botApiErrorMessage(cause, '停用员工失败，请刷新后重试。'));
    }
  } finally {
    if (deactivating.value === member.id) deactivating.value = undefined;
  }
}

function discard() {
  editing.value = undefined;
  deactivating.value = undefined;
  clear();
}

watch(
  [
    () => auth.session?.user?.id,
    allowed,
    localAccess,
    namedAdmin,
    () => auth.can('commerce.subscriptions.resolve'),
  ],
  () => {
    discard();
    void reset();
  },
  { immediate: true },
);
onDeactivated(discard);
onActivated(() => {
  if (!loading.value) void refresh();
});
</script>

<template>
  <ManagementPage
    title="员工与权限"
    description="分配普通角色和独立的订阅资金处理权限，管理后台员工的登录资格。"
  >
    <Alert
      v-if="
        allowed &&
        localAccess &&
        !loading &&
        !failure &&
        typeof hasActiveSuperuser === 'boolean'
      "
      class="mb-4"
      show-icon
      :type="hasActiveSuperuser ? 'info' : 'warning'"
    >
      <template #message>
        {{
          hasActiveSuperuser
            ? '修改节点与通知参数需要登录超级管理员账号'
            : '创建首个超级管理员'
        }}
      </template>
      <template #description>
        <template v-if="!hasActiveSuperuser">
          当前没有可用的员工超级管理员。请在项目根目录使用当前开发数据库运行
          <code class="break-words"
            >uv run --locked python manage.py createsuperuser</code
          >， 按提示设置用户名和密码，完成后刷新页面。
        </template>
        <template v-else>
          本地开发身份只能查看超级管理员及已获订阅资金授权的员工。修改授权须登录超级管理员账号。
          <RouterLink
            :to="{
              path: LOGIN_PATH,
              query: { redirect: '/admin/settings' },
            }"
          >
            登录超级管理员并前往运行设置
          </RouterLink>
        </template>
      </template>
    </Alert>
    <Card v-if="allowed" :key="auth.session?.user?.id ?? 'local'">
      <template #title>
        <div class="management-toolbar">
          <h2 class="text-base font-semibold">员工列表</h2>
          <ListSearchToolbar
            v-model="keyword"
            label="搜索员工"
            placeholder="搜索用户名、姓名或邮箱"
            @refresh="refresh"
            @reset="reset"
            @search="search"
          >
            <Button type="primary" @click="editing = null">新增员工</Button>
          </ListSearchToolbar>
        </div>
      </template>
      <Alert
        v-if="failure"
        :message="botApiErrorMessage(failure.cause, '无法读取员工列表。')"
        show-icon
        type="error"
      />
      <Table
        v-else
        :columns="columns"
        :data-source="items"
        :loading="loading"
        :pagination="{
          current: pagination.page,
          pageSize: pagination.pageSize,
          total: pagination.total,
          showSizeChanger: true,
          showTotal: (total: number) => `共 ${total} 人`,
        }"
        :scroll="{ x: 970 }"
        row-key="id"
        @change="changePage"
      >
        <template #bodyCell="{ column, record }">
          <template v-if="column.key === 'roles'">
            <Tag v-if="record.is_superuser" color="purple">超级管理员</Tag>
            <Tag v-for="role in record.roles" :key="role" color="blue">{{
              role
            }}</Tag>
            <span v-if="!record.is_superuser && !record.roles.length"
              >未分配</span
            >
          </template>
          <template v-else-if="column.key === 'funds'">
            <span v-if="record.is_superuser">超管自带</span>
            <Tag
              v-else-if="record.can_resolve_subscriptions === true"
              :color="record.is_active ? 'gold' : 'default'"
            >
              {{
                record.is_active ? '已授权 · 全部机器人' : '已停用，授权保留'
              }}
            </Tag>
            <span v-else>{{
              record.can_resolve_subscriptions === false ? '未授权' : '未知'
            }}</span>
          </template>
          <template v-else-if="column.key === 'is_active'">
            <Tag :color="record.is_active ? 'success' : 'default'">
              {{ record.is_active ? '启用' : '停用' }}
            </Tag>
          </template>
          <template v-else-if="column.key === 'action'">
            <span v-if="readOnly(record as StaffMember)">只读</span>
            <Space v-else>
              <Button
                size="small"
                :disabled="deactivating !== undefined"
                @click="editing = record as StaffMember"
                >编辑</Button
              >
              <Popconfirm
                v-if="record.is_active && !record.is_superuser"
                :title="`确认停用员工 ${record.username}？`"
                ok-text="确认停用"
                cancel-text="取消"
                @confirm="deactivate(record as StaffMember)"
              >
                <Button
                  danger
                  size="small"
                  :loading="deactivating === record.id"
                  :disabled="deactivating !== undefined"
                  >停用</Button
                >
              </Popconfirm>
            </Space>
          </template>
        </template>
      </Table>
    </Card>
    <Card v-else><p>当前账号无权管理员工。</p></Card>
    <StaffEditor
      v-if="allowed && editing !== undefined"
      :member="editing"
      :can-authorize="canAuthorize"
      @cancel="editing = undefined"
      @saved="afterSave"
    />
  </ManagementPage>
</template>
