<script lang="ts" setup>
import type { EntityOption } from '../use-entity-options';

import type { CommerceService } from '#/api/commerce-services';

import { computed, onBeforeUnmount, shallowRef } from 'vue';

import {
  Alert,
  Button,
  Drawer,
  Empty,
  Input,
  message,
  Pagination,
  Spin,
  Tag,
} from 'ant-design-vue';

import { BotApiError, botApiErrorMessage } from '#/api/bot-api-error';
import { getCommerceServicesApi } from '#/api/commerce-services';

import { useLatestList } from '../use-latest-list';
import ProductBotSelect from './product-bot-select.vue';
import ProductServiceEditor from './product-service-editor.vue';

const props = defineProps<{
  initialBot?: EntityOption;
  picking?: boolean;
}>();
const emit = defineEmits<{
  close: [];
  changed: [];
  choose: [CommerceService];
}>();
const bot = shallowRef(props.initialBot);
const keyword = shallowRef('');
const applied = shallowRef('');
const editor = shallowRef<{ target?: CommerceService }>();
const title = computed(() => {
  if (editor.value)
    return editor.value.target ? '编辑订阅服务' : '新增订阅服务';
  return props.picking ? '选择订阅服务' : '订阅服务管理';
});
const { clear, failure, items, load, loading, pagination } =
  useLatestList<CommerceService>(
    async (page, signal) => {
      const id = bot.value?.value;
      const result = await getCommerceServicesApi(
        { ...page, bot: id, search: applied.value || undefined },
        signal,
      );
      if (id && result.results.some((service) => service.bot !== id))
        throw new BotApiError(undefined, '服务与所选机器人不一致，请刷新。');
      return result;
    },
    {
      isInvalidPage: (error) =>
        error instanceof BotApiError && error.status === 404,
    },
  );
function search() {
  clear();
  applied.value = keyword.value.trim();
  pagination.page = 1;
  return load();
}
function saved(service: CommerceService) {
  message.success(`已保存服务「${service.name}」`);
  editor.value = undefined;
  keyword.value = '';
  bot.value = {
    value: service.bot,
    label: `${service.bot_name} · #${service.bot}`,
  };
  emit('changed');
  return search();
}
function closeEditor() {
  editor.value = undefined;
  emit('changed');
  return load();
}
void load();
onBeforeUnmount(clear);
</script>

<template>
  <Drawer
    open
    width="min(560px, 100vw)"
    :title="title"
    :closable="!editor"
    :keyboard="!editor"
    :mask-closable="!editor"
    @close="emit('close')"
  >
    <ProductServiceEditor
      v-if="editor"
      :bot="bot"
      :fixed-bot="!!picking"
      :target="editor.target"
      @saved="saved"
      @close="closeEditor"
    />
    <div v-else class="grid min-w-0 gap-4">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span v-if="picking" class="break-all">{{ bot?.label }}</span>
        <ProductBotSelect
          v-else
          v-model="bot"
          class="w-52 max-w-full"
          filter
          @update:model-value="search"
        />
        <Button type="primary" @click="editor = {}">新增服务</Button>
      </div>
      <Input.Search
        v-model:value="keyword"
        allow-clear
        aria-label="搜索订阅服务"
        placeholder="服务名称或编号"
        :maxlength="128"
        @search="search"
      />
      <Alert
        v-if="failure"
        type="error"
        :message="botApiErrorMessage(failure.cause, '订阅服务加载失败。')"
      >
        <template #action
          ><Button size="small" @click="load">重试</Button></template
        >
      </Alert>
      <Spin v-else-if="loading" class="block py-12" />
      <Empty
        v-else-if="!items.length"
        :description="
          applied
            ? '没有匹配的订阅服务'
            : '暂无服务，请先新增服务，再配置套餐。'
        "
      />
      <template v-else>
        <article v-for="item in items" :key="item.id" class="service-row">
          <div class="flex flex-wrap items-center gap-2">
            <strong class="break-all">{{ item.name }}</strong>
            <Tag v-if="item.kind === 'external'">外部 API · 草稿</Tag>
            <Tag v-else :color="item.enabled ? 'success' : 'default'">
              私人定时提醒 · {{ item.enabled ? '已启用' : '已停用' }}
            </Tag>
          </div>
          <span class="text-muted-foreground text-xs"
            >{{ item.bot_name }} · #{{ item.bot }}　编号 {{ item.key }}</span
          >
          <p v-if="item.description" class="mb-0">{{ item.description }}</p>
          <div class="flex flex-wrap justify-end gap-2">
            <Button size="small" @click="editor = { target: item }"
              >编辑服务</Button
            >
            <Button
              size="small"
              type="primary"
              ghost
              @click="emit('choose', item)"
            >
              {{ picking ? '选用服务' : '添加套餐' }}
            </Button>
          </div>
        </article>
        <Pagination
          class="flex flex-wrap justify-end"
          :current="pagination.page"
          :page-size="pagination.pageSize"
          :total="pagination.total"
          :show-size-changer="false"
          @change="
            (page: number) => {
              pagination.page = page;
              load();
            }
          "
        />
      </template>
    </div>
  </Drawer>
</template>

<style scoped>
.service-row {
  display: grid;
  gap: 0.5rem;
  min-width: 0;
  padding-bottom: 1rem;
  overflow-wrap: anywhere;
  border-bottom: 1px solid var(--bot-border);
}
</style>
