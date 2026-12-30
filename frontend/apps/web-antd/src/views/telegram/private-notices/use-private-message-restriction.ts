import { computed } from 'vue';

import { useAuthStore } from '#/store';

// 网络设置和发送页共用私聊前置条件。任务心跳只代表共享进程，无法证明某项业务获准发送。
export function usePrivateMessageRestriction() {
  const auth = useAuthStore();
  return computed(() => {
    if (!auth.can('settings.manage')) return '请联系管理员核对运行设置权限。';
    if (!auth.moduleEnabled('private_notices'))
      return '私聊通知模块已关闭，请在模块管理中重新开启。';
    if (
      !['broadcasts.manage', 'directory.read', 'bots.read'].every((key) =>
        auth.can(key),
      )
    ) {
      return '当前账号没有通过机器人发送私聊消息的权限。';
    }
    if (!auth.moduleEnabled('telegram')) {
      return '要发送私聊消息，请在模块管理中开启机器人轮询与投递，再核对消息群发及投递进程。';
    }
    if (!auth.moduleEnabled('broadcasts')) {
      return '要发送私聊消息，请在模块管理中开启消息群发。';
    }
    if (!auth.moduleEnabled('private_messages')) {
      return '单人私聊发送已暂停，请先核对待发消息，再在模块管理中开启「单人私聊发送」。';
    }
    return '';
  });
}
