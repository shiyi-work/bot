import { formatCommerceTime } from './commerce-display';

// Date 只负责整秒和时区换算，原回执的六位小数直接用于排序、展示和提交。
export function caseTimeUtc(value: string, defaultZone = '') {
  if (typeof value !== 'string') return;
  const match =
    /^(\d{4}-\d{2}-\d{2})[ T]([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d)(?:\.(\d{1,6}))?)?(?: ?(Z|[+-]\d{2}:\d{2}))?$/u.exec(
      value.trim(),
    );
  if (!match) return;
  const [, day, hour, minute, second = '00', fraction = '', zone = defaultZone] =
    match;
  if (!zone) return;
  const whole = `${day}T${hour}:${minute}:${second}`;
  const date = new Date(`${whole}Z`);
  // 拒绝被浏览器自动进位到下个月的日期。
  if (!Number.isFinite(date.getTime()) || !date.toISOString().startsWith(whole))
    return;
  const timestamp = Date.parse(`${whole}${zone}`);
  if (!Number.isFinite(timestamp)) return;
  return new Date(timestamp)
    .toISOString()
    .replace('.000Z', `.${fraction.padEnd(6, '0')}Z`);
}

export function formatCaseTime(value: string) {
  const utc = caseTimeUtc(value);
  if (!utc) return '—';
  const whole = formatCommerceTime(`${utc.slice(0, 19)}Z`, 'YYYY-MM-DD HH:mm:ss');
  return `${whole}.${utc.slice(20, 26)} +08:00`;
}
