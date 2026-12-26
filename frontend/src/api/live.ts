import type { Metric, Value } from './models';
export const liveMetrics = {
  charge_load_kw: '充电负荷',
  charging_veh_count: '充电车辆',
  veh_count: '车流量',
  load_ratio: '负载率',
  online_pile_count: '在线桩数',
};
export type LiveKey = keyof typeof liveMetrics;
export type LiveWindow = { start: string; end: string; slot: number; phase: 'provisional' | 'final' };
export type LiveOverview = {
  date: string;
  window: LiveWindow | null;
  connection: { message: string; state: 'waiting' | 'running' | 'stale'; last_update: string | null };
  metrics: Record<string, Metric>;
  comparison: {
    metric: LiveKey;
    unit: string;
    offline_value: Value;
    realtime_value: Value;
    difference: Value;
  }[];
};
export type Reading = LiveWindow & { value: Value };
export type Rule = {
  rule_id: string;
  description: string;
  unit: string;
  adjustable: boolean;
  enabled: boolean;
  threshold: number;
  level: string;
};
export type LiveAlert = {
  alert_id: string;
  rule_id: string;
  level: string;
  title: string;
  message: string;
  value: number;
  unit: string;
  district: string | null;
  street: string | null;
  grid_id: string | null;
  window_start: string;
  state: 'open' | 'acknowledged';
};
export type AlertList = { items: LiveAlert[]; total: number };
