export function slotToClock(slot: number): string {
  const clamped = Math.max(1, Math.min(96, Math.round(slot)));
  const totalMin = (clamped - 1) * 15;
  const hh = String(Math.floor(totalMin / 60)).padStart(2, '0');
  const mm = String(totalMin % 60).padStart(2, '0');
  return `${hh}:${mm}`;
}

function normalizeClockKey(clock: string): string {
  const m = clock.trim().match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return clock.trim();
  return `${m[1].padStart(2, '0')}:${m[2]}`;
}

export function humanizeClockText(raw: string): string {
  if (!raw) return '';
  let text = raw;

  // Strip redundant parenthetical slot annotations right after an existing HH:MM (or HH:MM–HH:MM) clock string
  text = text.replace(
    /(\d{1,2}:\d{2}(?:\s*[-–—~至]\s*\d{1,2}:\d{2})?)\s*[（(]\s*(?:(?:即|对应|为)\s*)?(?:slot\s*[:=#]?\s*\d{1,2}(?:\s*[-–—~至]\s*(?:slot\s*)?\d{1,2})?|第\s*\d{1,2}(?:\s*[-–—~至]\s*\d{1,2})?\s*个?时段|时段\s*[:=#]?\s*\d{1,2}(?:\s*[-–—~至]\s*\d{1,2})?)\s*[）)]/gi,
    '$1',
  );

  // Convert slot ranges like "slot 69-80", "第 69 至 80 时段", "时段 69-80"
  text = text.replace(
    /(?:\bslot\s*[:=#]?\s*(\d{1,2})\s*[-–—~至]\s*(?:slot\s*)?(\d{1,2})\b|第\s*(\d{1,2})\s*[-–—~至]\s*(\d{1,2})\s*个?时段|(?<![0-9:])时段\s*[:=#]?\s*(\d{1,2})\s*[-–—~至]\s*(\d{1,2})\b)/gi,
    (match, s1, e1, s2, e2, s3, e3) => {
      const from = Number(s1 ?? s2 ?? s3);
      const to = Number(e1 ?? e2 ?? e3);
      if (!Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to > 96) {
        return match;
      }
      if (from > to) return match;
      return `${slotToClock(from)}–${to === 96 ? '24:00' : slotToClock(to + 1)}`;
    },
  );

  // Convert "第 72 时段" / "第72个时段"
  text = text.replace(/第\s*(\d{1,2})\s*个?时段/g, (match, numStr) => {
    const n = Number(numStr);
    return Number.isInteger(n) && n >= 1 && n <= 96 ? slotToClock(n) : match;
  });

  // Convert "slot 72" / "slot72" / "slot=72"
  text = text.replace(/\bslot\s*[:=#]?\s*(\d{1,2})\b/gi, (match, numStr) => {
    const n = Number(numStr);
    return Number.isInteger(n) && n >= 1 && n <= 96 ? slotToClock(n) : match;
  });

  // Convert "时段 72" / "时段=72" (never matches "96 时段" or "5 时段")
  text = text.replace(/(?<![0-9:])时段\s*[:=#]?\s*(\d{1,2})\b/g, (match, numStr) => {
    const n = Number(numStr);
    return Number.isInteger(n) && n >= 1 && n <= 96 ? slotToClock(n) : match;
  });

  // Deduplicate any adjacent identical clock pair such as "17:45（17:45）" or "17:45 (17:45)"
  text = text.replace(
    /(\d{1,2}:\d{2})\s*[（(]\s*(?:(?:即|对应|为)\s*)?(\d{1,2}:\d{2})\s*[）)]/g,
    (match, firstClock: string, secondClock: string) =>
      normalizeClockKey(firstClock) === normalizeClockKey(secondClock) ? firstClock : match,
  );
  text = text.replace(
    /(\d{1,2}:\d{2}\s*[-–—~至]\s*\d{1,2}:\d{2})\s*[（(]\s*\1\s*[）)]/g,
    '$1',
  );
  text = text.replace(
    /(\d{1,2}:\d{2})\s*[，,、/]\s*(\d{1,2}:\d{2})\b/g,
    (match, firstClock: string, secondClock: string) =>
      normalizeClockKey(firstClock) === normalizeClockKey(secondClock) ? firstClock : match,
  );

  return text;
}

export const formatHumanClockText = humanizeClockText;
