import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

export const STAFF_ROLES = ['Bot 只读', 'Bot 运营', 'Bot 商城审核'] as const;
export type StaffRole = (typeof STAFF_ROLES)[number];

export interface StaffMember {
  can_resolve_subscriptions?: boolean;
  date_joined: string;
  email: string;
  first_name?: string;
  id: number;
  is_active: boolean;
  is_debug_operator?: boolean;
  is_superuser: boolean;
  last_login: null | string;
  name: string;
  roles: StaffRole[];
  username: string;
}

export interface StaffPayload {
  can_resolve_subscriptions?: boolean;
  email?: string;
  is_active?: boolean;
  name?: string;
  password?: string;
  roles?: StaffRole[];
  username: string;
}

export interface StaffListMetadata {
  can_manage_subscription_grants?: boolean;
  has_active_superuser?: boolean;
}

export function getStaffApi(params: PaginatedQuery) {
  return requestBotApi<DrfPaginatedResponse<StaffMember> & StaffListMetadata>(
    '/staff/',
    {
      params,
    },
  );
}

const validationFields = [
  'username',
  'name',
  'email',
  'password',
  'roles',
  'can_resolve_subscriptions',
] as const;

export function createStaffApi(data: StaffPayload) {
  return requestBotApi<StaffMember>(
    '/staff/',
    { data, method: 'POST' },
    validationFields,
  );
}

export function updateStaffApi(id: number, data: Partial<StaffPayload>) {
  return requestBotApi<StaffMember>(
    `/staff/${id}/`,
    { data, method: 'PATCH' },
    validationFields,
  );
}

export function deactivateStaffApi(id: number) {
  return requestBotApi<void>(`/staff/${id}/`, { method: 'DELETE' });
}
