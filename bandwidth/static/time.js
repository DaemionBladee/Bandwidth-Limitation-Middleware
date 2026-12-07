/* Date formatting in policy and dashboard timezones. */
const zoneSupport = new Map(),
  formatters = new Map(),
  offsets = new Map();
let offsetMinute = 0;
const formatter = (key, options) => {
  if (!formatters.has(key)) formatters.set(key, new Intl.DateTimeFormat(undefined, options));
  return formatters.get(key);
};
export const supportedZone = (zone) => {
  if (!zoneSupport.has(zone)) {
    try {
      new Intl.DateTimeFormat('en', { timeZone: zone });
      zoneSupport.set(zone, true);
    } catch {
      zoneSupport.set(zone, false);
    }
  }
  return zoneSupport.get(zone);
};

export const formatDate = (value, zone, full = false) =>
  value
    ? formatter(`date:${zone}:${full}`, {
        month: 'short',
        day: 'numeric',
        ...(full ? { year: 'numeric' } : {}),
        hour: '2-digit',
        minute: '2-digit',
        timeZone: supportedZone(zone) ? zone : 'UTC',
        hourCycle: 'h23',
      }).format(new Date(value))
    : '—';
export function localDateTime(value, zone) {
  if (!value) return '';
  const parts = formatter(`local-date-time:${zone}`, {
    timeZone: supportedZone(zone) ? zone : 'UTC',
    calendar: 'iso8601',
    numberingSystem: 'latn',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(new Date(value));
  const { year, month, day, hour, minute, second } = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${year.padStart(4, '0')}-${month}-${day}T${hour}:${minute}:${second}`;
}
export const zoneOffset = (zone) => {
  const minute = Math.floor(Date.now() / 60000);
  if (minute !== offsetMinute) {
    offsets.clear();
    offsetMinute = minute;
  }
  if (!offsets.has(zone)) {
    try {
      offsets.set(
        zone,
        new Intl.DateTimeFormat('en', { timeZone: zone, timeZoneName: 'longOffset' })
          .formatToParts(new Date())
          .find((p) => p.type === 'timeZoneName')
          .value.replace('GMT', 'UTC')
          .replace(/^UTC$/, 'UTC+00:00'),
      );
    } catch {
      offsets.set(zone, '');
    }
  }
  return offsets.get(zone);
};
export const zoneLabel = (zone) => `${zone.replaceAll('_', ' ')} · ${zoneOffset(zone)}`;

export function localDay(value, zone) {
  const parts = formatter(`day:${zone}`, {
    timeZone: zone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date(value));
  const part = (key) => parts.find((p) => p.type === key).value;
  return `${part('year')}-${part('month')}-${part('day')}`;
}
