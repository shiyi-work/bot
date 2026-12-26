import type { OrderHandlingStatus } from '#/api/commerce';
import type { CommerceOrder, OrderStatus } from '#/api/commerce-orders';

import dayjs from 'dayjs';
import timezone from 'dayjs/plugin/timezone.js';
import utc from 'dayjs/plugin/utc.js';

dayjs.extend(utc);
dayjs.extend(timezone);

export const handlingOptions = [
  { label: '未处理', value: 'unhandled' },
  { label: '处理中', value: 'processing' },
  { label: '已处理', value: 'handled' },
] satisfies { label: string; value: OrderHandlingStatus }[];

export function handlingLabel(status?: OrderHandlingStatus) {
  return handlingOptions.find((item) => item.value === status)?.label ?? '—';
}

export const orderStatuses = [
  { color: 'processing', label: '待交付', value: 'paid' },
  { color: 'success', label: '已交付', value: 'delivered' },
  { color: 'warning', label: '开通核实中', value: 'pending' },
  { color: 'default', label: '未开通', value: 'failed' },
] satisfies { color: string; label: string; value: OrderStatus }[];

export function orderStatus(status: OrderStatus) {
  return (
    orderStatuses.find((item) => item.value === status) ?? {
      color: 'default',
      label: '状态未知',
    }
  );
}

export function paymentLabel(order: CommerceOrder) {
  if (order.payment_channel === 'cdk') return '商品码兑换 · 未扣余额';
  switch (order.hold_status) {
    case 'manual':
      return '余额冻结 · 待人工核实';
    case 'pending':
      return '余额冻结 · 自动核实中';
    case 'released':
      return '已解冻 · 未扣余额';
    case 'settled':
      return '余额支付 · 已结算';
    default:
      return order.status === 'paid' || order.status === 'delivered'
        ? '余额支付'
        : '未扣余额';
  }
}

export function formatCommerceTime(
  value: string,
  format = 'YYYY-MM-DD HH:mm:ss Z',
) {
  return dayjs(value).tz('Asia/Shanghai').format(format);
}
