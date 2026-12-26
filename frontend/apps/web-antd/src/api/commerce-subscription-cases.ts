import type { CommerceCurrency } from './commerce';
import type { DrfPaginatedResponse, PaginatedQuery } from './pagination';

import { requestBotApi } from './bot-api-error';

export type CaseStatus = 'manual' | 'released' | 'settled';

export interface SubscriptionCase {
  amount: string;
  bot: number;
  bot_name: string;
  created_at: string;
  currency: CommerceCurrency;
  deadline: string;
  effective_at: null | string;
  late_result: '' | 'failure' | 'success';
  manual_at: null | string;
  operation_id: string;
  product_name: string;
  quantity: number;
  resolved_at: null | string;
  service_name: string;
  status: CaseStatus;
  version: number;
}

interface CaseEvidence {
  evidence: string;
  operator_id: null | number;
  reason: string;
}

export interface SubscriptionCaseDetail extends CaseEvidence, SubscriptionCase {
  events: (CaseEvidence & {
    created_at: string;
    effective_at: null | string;
    kind: string;
    version: number;
  })[];
  order_created_at: string;
}

export type CaseResolution = {
  confirmed: true;
  evidence: string;
  reason: string;
  version: number;
} & ({ decision: 'release' } | { decision: 'settle'; effective_at: string });

const path = '/commerce/subscription-cases/';

export function getSubscriptionCasesApi(
  params: PaginatedQuery & { bot?: number; status: 'all' | CaseStatus },
  signal?: AbortSignal,
) {
  return requestBotApi<DrfPaginatedResponse<SubscriptionCase>>(
    path,
    { params, signal },
    ['bot', 'status', 'search'],
  );
}

export function getSubscriptionCaseApi(id: string, signal: AbortSignal) {
  return requestBotApi<SubscriptionCaseDetail>(
    `${path}${encodeURIComponent(id)}/`,
    { signal },
  );
}

export function resolveSubscriptionCaseApi(id: string, data: CaseResolution) {
  return requestBotApi<SubscriptionCaseDetail>(
    `${path}${encodeURIComponent(id)}/resolve/`,
    { data, method: 'POST' },
    ['version', 'decision', 'effective_at', 'reason', 'evidence', 'confirmed'],
  );
}
