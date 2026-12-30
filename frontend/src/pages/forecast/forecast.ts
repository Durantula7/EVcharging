import type { Ref } from 'vue';
import { useAsyncResource } from '@/composables/useAsyncResource';
import type { Query } from '@/api/request';
import type { Grid, Value } from '@/api/models';

export const risks = {
  overload: '过载风险',
  queue: '排队风险',
  normal: '正常',
  missing: '缺失',
};
export type Warning = {
  target_date: string;
  target_slot: number;
  horizon?: number;
  risk: keyof typeof risks;
  overload_count?: number;
  queue_count?: number;
  missing_count?: number;
};
export type Score = {
  label: string;
  valid_count: number;
  wape: Value;
  city_wape: Value;
  mae_kw: Value;
  rmse_kw: Value;
};
export type Summary = {
  date: string;
  slot: number;
  model_name: string;
  placeholder: boolean;
  evaluation_scope: string;
  metrics: {
    wape: Value;
    mae_kw: Value;
    rmse_kw: Value;
    baseline_wape: Value;
    valid_count?: number;
    relative_improvement?: Value;
    no_gap_wape?: Value;
    no_gap_count?: number;
    city_wape?: Value;
    candidate_count?: number;
    prediction_only_count?: number;
    missing_or_dirty_count?: number;
    inflated_count?: number;
    periods?: Score[];
    benchmarks?: Score[];
  };
  warnings: Warning[];
};
export type Sample = {
  slot: number;
  actual_kw: Value;
  predicted_kw: Value;
  lower_kw: Value;
  upper_kw: Value;
  baseline_kw?: Value;
  forecast_total_kw?: Value;
  prediction_only_count?: number;
  prediction_only_kw?: Value;
  paired_predicted_kw?: Value;
  valid_count?: number;
  expected_count?: number;
  error_kw?: Value;
  absolute_error_kw?: Value;
  relative_error?: Value;
};
export type Series = {
  model_name?: string;
  points: Sample[];
  band_method: string;
  placeholder: boolean;
};
export type Detail = Grid & {
  issued_at: string;
  predicted_charge_load_kw: Value;
  capacity_kw: Value;
  predicted_charging_veh_count: Value;
  pile_count: Value;
  overload_threshold: Value;
  queue_threshold: Value;
  risk: keyof typeof risks;
};
export type ForecastAlert = Grid & {
  alert_id: string;
  rule_id: string;
  target_slot: number;
  target_date: string;
  message: string;
  state: 'open' | 'acknowledged';
  predicted_value: number;
  threshold: number;
  unit: string;
};
export type Rule = {
  rule_id: string;
  threshold: number;
  enabled: boolean;
  description: string;
  adjustable: boolean;
};

export function issuance(date: string, slot: number) {
  if (slot > 1) return { date, slot: slot - 1 };
  const day = new Date(date + 'T00:00:00Z');
  day.setUTCDate(day.getUTCDate() - 1);
  return { date: day.toISOString().slice(0, 10), slot: 96 };
}

// Don't compare a whole-city forecast with the measured subtotal during a partial outage.
export function predictionOnly(p?: Sample) {
  return !!p && p.predicted_kw != null && (p.actual_kw == null || p.valid_count === 0);
}

export function deviation(point?: Sample) {
  if (point?.predicted_kw == null || point.actual_kw == null || point.valid_count === 0)
    return { signed: null, absolute: null, relative: null };
  const signed = point.error_kw ?? point.predicted_kw - point.actual_kw;
  const absolute = point.absolute_error_kw ?? Math.abs(signed);
  return {
    signed,
    absolute,
    relative: point.actual_kw === 0 ? null : absolute / Math.abs(point.actual_kw),
  };
}

// A new selection clears the old result immediately. Late responses cannot replace newer data.
// Keep passSignal: false so request('/forecast/' + path, params) preserves its exact 2-argument call signature.
export function useForecast<T>(
  query: () => { path: string; params?: Query } | undefined,
  enabled?: Ref<boolean>,
  batch?: () => string | null | undefined,
) {
  return useAsyncResource<T>(
    () => {
      const options = query();
      return options ? { path: '/forecast/' + options.path, params: options.params } : undefined;
    },
    {
      passSignal: false,
      keepPrevious: false,
      enabled,
      validate: (response) => {
        const experiment = query()?.params?.experiment;
        if (experiment && response.meta.experiment && response.meta.experiment !== experiment) {
          throw Error('返回的预测模式与当前选择不符，请重新加载。');
        }
        if (batch?.() && batch() !== response.meta.batch_id) {
          throw Error('预测批次已切换，请重新加载。');
        }
        if (response.meta.status === 'unavailable' || !response.data) {
          throw Error('当前时段未返回结果');
        }
      },
    },
  );
}
