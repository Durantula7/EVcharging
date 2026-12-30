<script setup lang="ts">
import { defineAsyncComponent } from 'vue';
import { format, timeLabel, type Heat } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';
import ForecastCurve from './ForecastCurve.vue';
import ForecastVisuals from './ForecastVisuals.vue';
import { indicators, type Indicator } from './analysis';
import type { Sample, Series, Summary, Warning } from './forecast';
import { isEvaluation, views, type View } from './views';

const ForecastAnalysis = defineAsyncComponent(async () => {
  const mod = await import('./ForecastAnalysis.vue');
  return mod.default ?? mod;
});

defineProps<{
  view: Exclude<View, 'overview' | 'map'>;
  grid: string;
  area: string;
  blind: boolean;
  preview: boolean;
  spatial: boolean;
  globalView: boolean;
  horizon: number;
  selectedSlot: number;
  baseline: boolean;
  hasBaseline: boolean;
  indicator: Indicator;
  curve: Series | null;
  curvePending: boolean;
  seriesError: string;
  point?: Sample;
  diff: { signed: number | null; absolute: number | null; relative: number | null };
  unpaired: boolean;
  partial: boolean;
  summary: Summary | null;
  summaryPending: boolean;
  summaryError: string;
  metrics?: Summary['metrics'];
  target?: Warning;
  heat: Heat | null;
  heatPending: boolean;
  mapError: string;
  hasMapParams: boolean;
}>();

const emit = defineEmits<{
  openView: [view: View];
  toggleBaseline: [];
  updateIndicator: [indicator: Indicator];
  choose: [slot: number];
  district: [name: string];
  focus: [];
  refreshSummary: [];
  reloadMap: [];
  reloadCurve: [];
}>();
</script>

<template>
  <section class="panel result-chart panel-enter" :data-chart="view">
    <div class="row chart-head">
      <h2>
        {{ views[view].name }}
        <small
          >{{ globalView ? '上海全市' : grid ? '网格 ' + grid : area || '上海全市' }} ·
          {{ blind && !preview ? '整日盲测' : '提前 ' + (spatial ? horizon * 15 : 15) + ' 分钟' }}
          {{ spatial ? ' · ' + timeLabel(selectedSlot) : '' }}
        </small>
      </h2>
      <div class="chart-head-tools">
        <div v-if="view === 'line'" class="key">
          <span>预测</span><span>实测</span>
          <button
            v-if="hasBaseline"
            type="button"
            :aria-pressed="baseline"
            @click="emit('toggleBaseline')"
          >
            同段均值基线
          </button>
          <span>误差带</span>
        </div>
        <div v-else-if="view === 'bars'" class="bar-key">
          <span>预测</span><span>实测</span><span>17–20 时故障窗口</span>
        </div>
        <div class="views" v-else-if="isEvaluation(view)" role="group" aria-label="比较指标">
          <button
            v-for="(name, key) in indicators"
            :key="key"
            type="button"
            :aria-pressed="indicator === key"
            @click="emit('updateIndicator', key)"
          >
            {{ name }}
          </button>
        </div>
        <small v-else-if="['bias', 'scatter', 'energy'].includes(view)" class="signs"
          ><i />低估 <i />高估</small
        >
        <button type="button" class="link" @click="emit('openView', 'overview')">
          返回总览 <Icon name="back" :size="16" />
        </button>
      </div>
    </div>

    <div class="chart-context" v-if="!globalView">
      <b>{{ timeLabel(selectedSlot) }}</b>
      <span
        >预测 <strong>{{ format(point?.predicted_kw, '', 2) }} kW</strong></span
      >
      <span v-if="unpaired">仅预测，当前时段无有效实测</span>
      <template v-else>
        <span
          >实测 <strong>{{ format(point?.actual_kw, '', 2) }} kW</strong></span
        >
        <span
          >偏差
          <strong
            >{{ (diff.signed ?? 0) > 0 ? '+' : '' }}{{ format(diff.signed, '', 2) }} kW</strong
          ></span
        >
        <span v-if="partial">有效配对 {{ format(point?.valid_count) }} 格</span>
      </template>
    </div>
    <div class="chart-context" v-else-if="view === 'models'">
      相同样本对比 <b>{{ format(metrics?.benchmarks?.[0]?.valid_count) }} 个网格时段</b>
      <span>{{ indicators[indicator] }} 越低越好</span>
    </div>
    <div class="chart-context" v-else-if="view === 'periods'">
      全日有效配对 <b>{{ format(metrics?.valid_count) }}</b>
      <span>剔除故障窗口后 <b>{{ format(metrics?.no_gap_count) }}</b></span>
    </div>
    <div class="chart-context" v-else-if="view === 'districts'">
      当前时段 · 各行政区 <b>平均绝对误差（kW）</b><span>缺测网格不计入排名</span>
    </div>
    <div class="chart-context" v-else>
      预测时段 <b>{{ timeLabel(selectedSlot) }}</b>
      <span>过载 {{ format(target?.overload_count) }} 格</span
      ><span>排队风险 {{ format(target?.queue_count) }} 格</span>
    </div>

    <div class="chart-stage">
      <StateView
        v-if="globalView && (summaryError || (spatial && mapError))"
        state="error"
        :message="summaryError || mapError"
        @retry="summaryError ? emit('refreshSummary') : emit('reloadMap')"
      />
      <SkeletonBlock
        v-else-if="globalView && ((summaryPending && !summary) || (spatial && heatPending && !heat))"
        variant="chart"
      />
      <StateView
        v-else-if="globalView && (!summary || (spatial && !heat))"
        state="empty"
        :message="summary && spatial && !hasMapParams ? '目标时段暂无完整预测' : '正在读取图表数据…'"
      />
      <StateView
        v-else-if="!globalView && seriesError"
        state="error"
        :message="seriesError"
        @retry="emit('reloadCurve')"
      />
      <StateView
        v-else-if="!globalView && preview && (grid || area)"
        state="empty"
        message="演示模式仅提供全市数据"
      >
        <template #action>
          <button type="button" class="link" @click="emit('focus')">查看全市</button>
        </template>
      </StateView>
      <SkeletonBlock v-else-if="!globalView && curvePending && !curve" variant="chart" />
      <StateView
        v-else-if="!globalView && !curve?.points.length"
        state="empty"
        :message="curve ? '暂无可用时段' : '正在读取数据…'"
      />
      <ForecastCurve
        v-else-if="view === 'line'"
        :points="curve?.points ?? []"
        :slot="selectedSlot"
        :show-baseline="hasBaseline && baseline"
        @choose="emit('choose', $event)"
      />
      <ForecastVisuals
        v-else-if="view === 'bars' || view === 'heat'"
        :key="view"
        :view="view"
        :points="curve?.points ?? []"
        :slot="selectedSlot"
        @choose="emit('choose', $event)"
      />
      <ForecastAnalysis
        v-else
        :view="view"
        :points="curve?.points ?? []"
        :slot="selectedSlot"
        :heat="heat ?? undefined"
        :metrics="metrics"
        :indicator="indicator"
        @choose="emit('choose', $event)"
        @district="emit('district', $event)"
      />
    </div>

    <div class="chart-note"><Icon name="help" :size="16" /><span>{{ views[view].help }}</span></div>
  </section>
</template>

<style scoped>
.result-chart {
  display: grid;
  grid-template-rows: auto auto minmax(0, 1fr) auto;
  gap: 12px;
  padding: 18px 22px 14px;
  min-height: 0;
  border-radius: var(--radius-md, 10px);
}
.chart-head {
  flex-wrap: wrap;
  gap: 8px 14px;
}
.chart-head h2 {
  font-size: var(--text-lg, 18px);
  flex-wrap: wrap;
}
.chart-head h2 small {
  font-size: var(--text-sm, 13px);
  font-weight: 400;
}
.chart-head-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 16px;
}
.chart-context,
.chart-note,
.signs,
.link {
  display: flex;
  align-items: center;
  gap: 8px;
}
.chart-context {
  flex-wrap: wrap;
  background: var(--bg-rail);
  border: 1px solid var(--border-hairline);
  border-radius: var(--radius-sm, 6px);
  padding: 8px 14px;
  gap: 8px 18px;
  color: var(--dim);
  font-size: var(--text-sm, 13px);
}
.chart-context strong,
.chart-context b {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  font-size: var(--text-md, 16px);
  color: var(--ink);
}
.chart-context > b:first-child {
  color: var(--accent);
  font-size: clamp(16px, 1.3vw, 20px);
}
.chart-stage {
  min-height: 0;
  min-width: 0;
  display: grid;
}
.chart-note {
  color: var(--dim);
  border-top: 1px solid var(--border-hairline);
  padding-top: 8px;
  font-size: var(--text-sm, 13px);
}
.link {
  background: var(--accent-soft);
  color: var(--accent);
  font-size: var(--text-sm, 13px);
  font-weight: 600;
  white-space: nowrap;
}
.signs i {
  height: 11px;
  width: 11px;
  background: #4973a8;
  border-radius: 3px;
  margin-left: 6px;
}
.signs i + i {
  background: #c15b36;
}
.views,
.bar-key,
.bar-key span,
.key {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
}
.views {
  padding: 3px;
  border-radius: var(--radius-sm, 6px);
  background: var(--bg-subtle);
  border: 1px solid var(--line);
  white-space: nowrap;
}
.views button {
  padding: 4px 10px;
  font-size: var(--text-sm, 13px);
  color: var(--ink-sub);
}
.views button[aria-pressed='true'] {
  background: var(--bg-card);
  color: var(--accent);
  font-weight: 600;
  box-shadow: var(--shadow-sm);
}
.bar-key {
  gap: 8px 14px;
  color: var(--ink-sub);
  font-size: var(--text-sm, 13px);
}
.bar-key span {
  gap: 6px;
  white-space: nowrap;
}
.bar-key span::before {
  content: '';
  width: 11px;
  height: 11px;
  border-radius: 3px;
  background: #12837d;
}
.bar-key span:nth-child(2)::before {
  background: #6f86b7;
}
.bar-key span:last-child::before {
  background: #f7e4db;
  border: 1px solid #e5bdae;
}
.key {
  gap: 8px 14px;
  font-size: var(--text-sm, 13px);
  color: var(--ink-sub);
}
.key button {
  padding: 3px 0;
}
.key button[aria-pressed='false'] {
  opacity: 0.6;
  text-decoration: line-through;
}
.key > *::before {
  display: inline-block;
  vertical-align: middle;
  content: '';
  width: 18px;
  margin-right: 6px;
  border-top: 3px dashed var(--accent);
}
.key span:nth-child(2)::before {
  border-top: 3px solid #536da5;
}
.key button::before {
  border-top: 3px dotted #bc863c;
}
.key span:last-child::before {
  border: 0;
  height: 10px;
  background: #b9dfd6;
}

@media (max-width: 1279px) {
  .result-chart {
    grid-template-rows: auto auto minmax(340px, 52dvh) auto;
  }
}

@media (max-width: 767px) {
  .result-chart {
    padding: 14px;
    grid-template-rows: auto auto minmax(300px, 48dvh) auto;
  }
}
</style>
