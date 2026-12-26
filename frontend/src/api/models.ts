import type { QualityFlag } from './client';
export type Value = number | null;
export type Metric = { value: Value; unit: string; quality: QualityFlag };
export type Card = Metric & {
  key: string;
  label: string;
  formula?: string;
  conversion?: string;
  source_table: string;
};
export type Overview = { kpis: Card[]; slot_metrics: Record<string, Metric>; grids_with_pile: number };
export type Grid = { grid_id: string; district: string; street: string; lng: number; lat: number };
export type Detail = { grid: Grid; metrics: Card[]; slot_metrics: Record<string, Metric> };
export type Point = Grid & Metric;
export type Heat = {
  points: Point[];
  color_domain: { max: number };
  unit: string;
  metric: string;
  mode: 'grid' | 'district';
  slot: number;
};
export type Ranked = { name: string; district: string; value: Value };
export type Structure = { group_key: string; count_share: number; capacity_share: number };
export type Series = { points: { slot: number; value: Value }[] };
export type Catalog = {
  history_daily: string[];
  history_slot: string[];
  definitions: { key: string; label: string; unit: string }[];
};
export type Screen = 'history' | 'forecast' | 'realtime';
export type Answer = {
  answer: string;
  link: {
    page: Screen;
    date?: string;
    slot?: number;
    focus?: string;
    street?: string;
    grid_id?: string;
    metric?: string;
  } | null;
  sources: { name: string; mode: string }[];
  chart_type?: 'single' | 'line' | 'bar_horizontal' | 'table' | 'none';
  plan?: { step: number; tool: string; summary: string; status: string }[];
  trace: { summary: string; tool: string; elapsed_ms?: number; sql?: string | null }[];
  sql?: string | null;
  follow_up_questions?: string[];
  chart?: {
    title: string;
    unit: string;
    rows?: Record<string, unknown>[];
    columns?: { key: string; label: string; unit?: string }[];
    points?: { slot: number; time_label?: string; value: Value }[];
  } | null;
};
export const timeLabel = (slot: number) =>
  slot === 0
    ? '全天'
    : String(Math.floor((slot - 1) / 4)).padStart(2, '0') +
      ':' +
      String(((slot - 1) % 4) * 15).padStart(2, '0');
export function format(v: Value | undefined, unit = '', digits = 1) {
  if (v == null || !Number.isFinite(v)) return '—';
  if (unit === 'ratio') return (100 * v).toFixed(2) + '%';
  return v.toLocaleString('zh-CN', { maximumFractionDigits: digits });
}
export const dailyKeys = [
  'energy_kwh',
  'avg_charge_load_kw',
  'load_ratio',
  'avg_veh_count',
  'avg_charging_veh_count',
  'pile_count',
];
export const slotKeys = [
  'charge_load_kw',
  'load_ratio',
  'veh_count',
  'charging_veh_count',
  'station_load_kw',
  'pv_gen_kw',
];
export function normalizeMetric(slot: number, metric: string) {
  const keys = slot ? slotKeys : dailyKeys;
  if (keys.includes(metric)) return metric;
  const i = (slot ? dailyKeys : slotKeys).indexOf(metric);
  if (slot)
    return (
      ['charge_load_kw', 'charge_load_kw', 'load_ratio', 'veh_count', 'charging_veh_count'][i] || keys[0]
    );
  return ['energy_kwh', 'load_ratio', 'avg_veh_count', 'avg_charging_veh_count'][i] || keys[0];
}

export type SupplyRow = Grid & { score: number; pile_count: number; quality: QualityFlag };
export type Supply = { items: SupplyRow[]; formula: string; scope_note: string };
