<script setup lang="ts">
import { format, timeLabel } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';
import ForecastAlerts from './ForecastAlerts.vue';
import ForecastRules from './ForecastRules.vue';
import {
  risks,
  type ForecastAlert,
  type Sample,
  type Series,
  type Summary,
  type Warning,
} from './forecast';
import type { View } from './views';

defineProps<{
  date: string;
  first: number;
  grid: string;
  region: { scope: string; id?: string };
  batch?: string | null;
  blind: boolean;
  preview: boolean;
  revision: number;
  active: number;
  issue: { date: string; slot: number };
  summary: Summary | null;
  summaryPending: boolean;
  summaryError: string;
  metrics?: Summary['metrics'];
  improvement?: number | null;
  target?: Warning;
  curve: Series | null;
  curvePending: boolean;
  seriesError: string;
  point?: Sample;
  diff: { signed: number | null; absolute: number | null; relative: number | null };
  unpaired: boolean;
  partial: boolean;
}>();

const emit = defineEmits<{
  openView: [view: View];
  openEvaluation: [];
  showRisk: [index: number];
  locate: [alert: ForecastAlert];
  focus: [];
  reloadCurve: [];
  refreshSummary: [];
  rulesChanged: [];
}>();
</script>

<template>
  <div class="overview panel-enter">
    <section class="panel current-values">
      <div class="row sec-head">
        <h2>
          当前时段
          <small
            >{{ grid ? '网格 ' + grid : region.id || '全市' }} ·
            {{ blind && !preview ? '整日盲测' : '提前 15 分钟' }} · kW</small
          >
        </h2>
        <div class="actions">
          <button type="button" class="link" @click="emit('openView', 'line')">
            查看趋势 <Icon name="forecast" :size="17" />
          </button>
          <button type="button" class="link" @click="emit('openView', 'map')">
            查看地图 <Icon name="pin" :size="17" />
          </button>
        </div>
      </div>

      <StateView
        v-if="seriesError"
        state="error"
        :message="'对比数据不可用 · ' + seriesError"
        class="sec-state"
        @retry="emit('reloadCurve')"
      />
      <StateView
        v-else-if="preview && region.id"
        state="empty"
        message="演示模式仅提供全市数据"
        class="sec-state"
      >
        <template #action>
          <button type="button" class="link" @click="emit('focus')">查看全市</button>
        </template>
      </StateView>
      <div v-else-if="curvePending && !curve" class="sec-skeleton">
        <SkeletonBlock variant="card" />
      </div>
      <StateView
        v-else-if="!point"
        state="empty"
        :message="curve ? '当前时段暂无结果' : '正在读取回测数据…'"
        class="sec-state"
      />
      <template v-else>
        <div class="readings" :class="{ unpaired }">
          <div>
            <small>预测负荷{{ partial && !grid ? ' · 配对小计' : '' }}</small
            ><b>{{ format(point.predicted_kw, '', 2) }}</b>
          </div>
          <div v-if="unpaired" class="only">
            <b>仅预测</b><span>缺少有效实测，保留预测和预警，不参与误差计算。</span>
          </div>
          <template v-else>
            <div>
              <small>实测负荷{{ partial && !grid ? ' · 配对小计' : '' }}</small
              ><b>{{ format(point.actual_kw, '', 2) }}</b>
            </div>
            <div>
              <small>偏差 · 预测减实测</small
              ><b :class="{ positive: (diff.signed ?? 0) > 0 }"
                >{{ diff.signed != null && diff.signed > 0 ? '+' : '' }}{{ format(diff.signed, '', 2) }}</b
              >
            </div>
            <div>
              <small>绝对误差</small><b>{{ format(diff.absolute, '', 2) }}</b>
            </div>
            <div>
              <small>绝对相对误差</small><b>{{ format(diff.relative, 'ratio') }}</b>
            </div>
          </template>
        </div>
        <div class="row notes">
          <span v-if="point.forecast_total_kw != null && !grid"
            >{{ region.id || '全市' }}预测总量 <b>{{ format(point.forecast_total_kw, '', 2) }} kW</b></span
          >
          <span v-if="point.lower_kw != null && point.upper_kw != null" :title="curve?.band_method"
            >预测区间 <b>{{ format(point.lower_kw) }} – {{ format(point.upper_kw) }} kW</b></span
          >
          <span v-if="point.actual_kw === 0">实测为零，相对误差无定义</span>
          <span v-if="point.valid_count != null"
            >有效配对 <b>{{ format(point.valid_count) }} / {{ format(point.expected_count) }}</b> 格</span
          >
          <span v-if="partial" class="caution"
            >仅预测 {{ format(point.prediction_only_count) }} 格，未计入对比</span
          >
        </div>
      </template>
    </section>

    <section class="panel evaluation">
      <div class="row sec-head">
        <h2>
          全日评估
          <small>全市 · {{ blind && !preview ? '整日盲测' : '单步预测' }} · 误差越低越好</small>
        </h2>
        <small v-if="metrics" class="eval-meta"
          >有效配对 {{ format(metrics.valid_count) }} · 仅预测
          {{ format(metrics.prediction_only_count) }} 个网格时段</small
        >
        <button
          v-if="metrics?.benchmarks"
          type="button"
          class="analyze"
          @click="emit('openEvaluation')"
        >
          查看评估明细 ↗
        </button>
      </div>
      <div class="scores" v-if="metrics">
        <div title="绝对误差总和 ÷ 实际负荷总和">
          <small>网格 WAPE ↓</small><b>{{ format(metrics.wape, 'ratio') }}</b>
        </div>
        <div>
          <small>基线 WAPE</small><b>{{ format(metrics.baseline_wape, 'ratio') }}</b>
        </div>
        <div>
          <small>{{ improvement != null && improvement < 0 ? '较基线上升' : '较基线降低' }}</small
          ><b :class="{ error: improvement != null && improvement < 0 }">{{
            format(improvement != null ? Math.abs(improvement) : null, 'ratio')
          }}</b>
        </div>
        <div>
          <small>MAE · kW</small><b>{{ format(metrics.mae_kw, '', 2) }}</b>
        </div>
        <div>
          <small>RMSE · kW</small><b>{{ format(metrics.rmse_kw, '', 2) }}</b>
        </div>
        <div>
          <small>剔除故障 WAPE</small><b>{{ format(metrics.no_gap_wape, 'ratio') }}</b>
        </div>
        <div title="每个时段先对有效网格求和，再计算绝对误差。不同网格的误差会相互抵消。">
          <small>全市曲线 WAPE</small><b>{{ format(metrics.city_wape, 'ratio') }}</b>
        </div>
      </div>
      <SkeletonBlock v-else-if="summaryPending && !summary" :lines="2" />
      <StateView
        v-else-if="summaryError"
        state="error"
        compact
        message="评估数据不可用"
        @retry="emit('refreshSummary')"
      />
      <StateView v-else state="empty" compact message="读取评估中…" />
    </section>

    <div class="bottom">
      <section class="panel risk">
        <div class="row sec-head">
          <h2>
            {{ region.id || '全市' }} · {{ blind && !preview ? '所选一小时风险' : '未来一小时风险' }}
          </h2>
          <small
            >{{
              blind && !preview
                ? date + '　00:00 统一发布'
                : issue.date + '　' + timeLabel(issue.slot) + ' 发布'
            }}
            · 点击定位地图</small
          >
        </div>
        <StateView
          v-if="summaryError"
          state="error"
          :message="'预警数据不可用 · ' + summaryError"
          @retry="emit('refreshSummary')"
        />
        <SkeletonBlock v-else-if="summaryPending && !summary" variant="card" />
        <div v-else-if="summary" class="windows">
          <button
            v-for="(w, i) in summary.warnings"
            :key="w.target_slot"
            type="button"
            :class="w.risk"
            :aria-pressed="active === i"
            :disabled="w.target_date !== date"
            @click="emit('showRisk', i)"
          >
            <div class="row">
              <strong>{{ timeLabel(w.target_slot) }}</strong>
              <small
                >{{ w.target_date !== date ? '次日 · ' : ''
                }}{{ blind && !preview ? '盲测' : '+' + (w.horizon || i + 1) * 15 + ' 分' }}</small
              >
            </div>
            <b><i />{{ risks[w.risk] }}</b>
            <small v-if="w.overload_count != null"
              >过载 {{ w.overload_count }} · 排队风险 {{ w.queue_count
              }}<template v-if="w.missing_count != null"> · 缺 {{ w.missing_count }}</template></small
            >
            <small v-else>{{ w.target_date }}</small>
          </button>
        </div>
        <StateView v-else state="empty" message="读取预警中…" />
        <ForecastRules v-if="!preview && summary" :issue="{ ...issue, experiment: blind ? 'blind' : 'rolling' }" @changed="emit('rulesChanged')" />
        <small v-else-if="preview" class="dim">本地演示仅供查看风险分布，无法调整阈值。</small>
      </section>
      <ForecastAlerts
        v-if="summary"
        :date="date"
        :from-slot="first"
        :preview="preview"
        :blind="blind"
        :version="revision"
        :region="region"
        :batch="batch"
        :grid="grid"
        :target="target?.target_slot"
        @locate="emit('locate', $event)"
      />
      <div v-else class="panel center-state">
        <SkeletonBlock v-if="summaryPending && !summaryError" variant="card" />
        <StateView
          v-else-if="summaryError"
          state="error"
          message="告警数据不可用"
          @retry="emit('refreshSummary')"
        />
        <StateView v-else state="empty" message="读取告警中…" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.overview,
.bottom {
  display: grid;
  min-width: 0;
  min-height: 0;
  gap: 14px;
}
.overview {
  grid-template-rows: auto auto minmax(0, 1fr);
}
.bottom {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.04fr);
}
.current-values,
.evaluation,
.risk {
  display: grid;
  min-height: 0;
  padding: 18px 22px;
  gap: 14px;
  border-radius: var(--radius-md, 10px);
  box-shadow: var(--shadow-sm);
}
.sec-head {
  flex-wrap: wrap;
  gap: 8px 14px;
}
.sec-state {
  min-height: 92px;
}
.sec-skeleton {
  padding: 6px 0;
}
.actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.link,
.analyze {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--accent-soft);
  color: var(--accent);
  font-size: var(--text-sm, 13px);
  font-weight: 600;
  white-space: nowrap;
}
h2 {
  font-size: var(--text-lg, 18px);
  flex-wrap: wrap;
}
h2 small,
.eval-meta,
.notes {
  font-size: var(--text-sm, 13px);
  font-weight: 400;
}
.readings,
.scores {
  display: grid;
  align-items: center;
  gap: 12px 0;
}
.readings {
  grid-template-columns: repeat(5, minmax(0, 1fr));
}
.readings.unpaired {
  grid-template-columns: minmax(200px, 280px) minmax(0, 1fr);
}
.only {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 14px;
  color: var(--dim);
  font-size: var(--text-sm, 13px);
}
.readings .only b {
  color: var(--warning);
  font-size: clamp(18px, 1.5vw, 23px);
  margin: 0;
}
.readings small,
.scores small {
  font-size: var(--text-sm, 13px);
  display: block;
}
.readings > div + div,
.scores > div + div {
  padding-left: 20px;
  border-left: 1px solid var(--line);
}
.readings b,
.scores b {
  display: block;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  font-size: var(--text-2xl, clamp(22px, 2vw, 32px));
  line-height: 1.2;
  margin-top: 6px;
  color: var(--ink);
}
.readings > div:first-child b,
.scores > div:first-child b,
.scores > div:nth-child(3) b:not(.error) {
  color: var(--accent);
}
.readings > div:nth-child(2):not(.only) b,
.scores > div:last-child b {
  color: var(--blue);
}
.readings b.positive,
.scores b.error,
.caution {
  color: var(--danger);
}
.notes {
  flex-wrap: wrap;
  justify-content: flex-start;
  gap: 6px 20px;
  padding-top: 10px;
  border-top: 1px solid var(--border-hairline);
  color: var(--ink-sub);
}
.notes b {
  font-weight: 600;
  color: var(--ink);
  margin-left: 6px;
}
.scores {
  grid-template-columns: repeat(7, minmax(0, 1fr));
}
.scores b {
  font-size: var(--text-xl, clamp(19px, 1.5vw, 26px));
}
.risk {
  grid-template-rows: auto minmax(0, 1fr) auto;
  padding: 16px 20px;
  gap: 12px;
}
.risk > .sec-head small {
  font-size: var(--text-sm, 13px);
}
.windows {
  --risk-ink: var(--dim);
  --risk-fill: #edf1ef;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  border-block: 1px solid var(--line);
}
.windows button {
  text-align: left;
  border-radius: 0;
  padding: 12px 10px;
  display: grid;
  gap: 4px;
  align-content: center;
  min-width: 0;
}
.windows button > small {
  font-size: var(--text-xs, 12px);
}
.windows button + button {
  border-left: 1px solid var(--line);
}
.windows button[aria-pressed='true'] {
  background: var(--risk-fill);
  box-shadow: inset 0 -3px var(--risk-ink);
}
.windows strong {
  font-weight: 600;
  font-size: clamp(19px, 1.4vw, 24px);
  font-variant-numeric: tabular-nums;
}
.windows b {
  display: flex;
  align-items: center;
  color: var(--risk-ink);
  gap: 6px;
  font-size: var(--text-base, 14px);
}
.windows i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--risk-ink);
  flex-shrink: 0;
}
.overload {
  --risk-ink: var(--danger);
  --risk-fill: var(--danger-soft);
}
.queue {
  --risk-ink: var(--warning);
  --risk-fill: var(--warning-soft);
}
.normal {
  --risk-ink: var(--success);
  --risk-fill: var(--success-soft);
}

@media (max-width: 1279px) {
  .overview {
    grid-template-rows: auto;
  }
  .bottom {
    grid-template-columns: minmax(0, 1fr);
  }
  .readings {
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 14px;
  }
  .readings.unpaired {
    grid-template-columns: minmax(0, 1fr);
  }
  .scores {
    grid-template-columns: repeat(auto-fit, minmax(135px, 1fr));
    gap: 14px;
  }
  .readings > div + div,
  .scores > div + div {
    padding-left: 0;
    border-left: 0;
  }
}

@media (max-width: 767px) {
  .current-values,
  .evaluation,
  .risk {
    padding: 14px 16px;
  }
  .readings,
  .scores {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
  }
  .readings.unpaired {
    grid-template-columns: minmax(0, 1fr);
  }
  .windows {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    border-bottom: 0;
  }
  .windows button {
    border-bottom: 1px solid var(--line);
  }
  .windows button:nth-child(odd) {
    border-left: 0;
  }
}
</style>
