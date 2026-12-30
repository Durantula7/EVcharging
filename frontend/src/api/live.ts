import type { StreamState } from './client';
import type { Metric, Value } from './models';
export const liveMetrics = {
  charge_load_kw: '充电负荷',
  charging_veh_count: '充电车辆',
  veh_count: '车流量',
  load_ratio: '负载率',
  online_pile_count: '在线桩数',
};
export type LiveKey = keyof typeof liveMetrics;
export const liveUnits: Record<LiveKey, string> = {
  charge_load_kw: 'kW', charging_veh_count: '辆', veh_count: '辆', load_ratio: 'ratio', online_pile_count: '根',
};
export const streamLabels: Record<StreamState, string> = {
  waiting: '等待数据', running: '实时流', review: '回看', stale: '断流', completed: '回放已结束',
};
export type LiveWindow = { start: string; end: string; slot: number; phase: 'provisional' | 'final' };
export type LiveOverview = {
  date: string;
  window: LiveWindow | null;
  connection: {
    message: string;
    state: StreamState;
    finalization?: 'pending' | 'overdue' | null;
    expected_windows?: number | null;
    final_windows?: number | null;
    end_window?: string | null;
    live_state?: Exclude<StreamState, 'review'>;
    run_id?: string | null;
    last_update: string | null;
  };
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
export type AlertList = { window?: LiveWindow | null; items: LiveAlert[]; total: number };
