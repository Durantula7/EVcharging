<script setup lang="ts">
import { format, timeLabel, type Heat, type Point } from '@/api/models';
import ShanghaiMap from '@/components/map/ShanghaiMap.vue';
import StateView from '@/components/ui/StateView.vue';
import { risks, type Detail, type Sample, type Summary, type Warning } from './forecast';
import { mapLabels, type Layer } from './visuals';
import type { View } from './views';

defineProps<{
  grid: string;
  district: string;
  street: string;
  blind: boolean;
  preview: boolean;
  active: number;
  seek?: number;
  horizon: number;
  layer: Layer;
  onlyMissing: boolean;
  hasMapParams: boolean;
  target?: Warning;
  summary: Summary | null;
  summaryError: string;
  heat: Heat | null;
  filtered: Heat | null;
  heatPending: boolean;
  mapError: string;
  selected?: Point;
  shownCount?: number;
  detail: Detail | null;
  detailError: string;
  point?: Sample;
  partial: boolean;
  searchError: string;
}>();

const emit = defineEmits<{
  openView: [view: View];
  toggleMissing: [];
  switchLayer: [layer: Layer];
  focus: [name?: string];
  selectGrid: [point: Point];
  reloadMap: [];
  reloadDetail: [];
}>();
</script>

<template>
  <section class="panel map panel-enter">
    <div class="row map-head">
      <h2>
        {{ mapLabels[layer] }}热力图
        <small v-if="target"
          >{{ target.target_date.slice(5) }}　{{ timeLabel(target.target_slot) }}
          ·
          {{
            layer === 'actual'
              ? '有效实测'
              : blind && !preview
                ? '整日盲测'
                : '提前 ' + horizon * 15 + ' 分钟'
          }}</small
        >
      </h2>
      <div class="map-head-actions">
        <button
          v-if="!preview"
          type="button"
          class="missing-filter"
          :aria-pressed="onlyMissing"
          @click="emit('toggleMissing')"
        >
          仅看缺测
        </button>
        <button type="button" class="link" @click="emit('openView', 'overview')">返回总览</button>
      </div>
    </div>

    <div class="map-canvas-wrap">
      <ShanghaiMap
        immersive
        :heat="filtered || null"
        :scale-max="filtered?.color_domain.max || 0"
        :district="district"
        :street="street"
        :selected="selected"
        @district="emit('focus', $event)"
        @grid="emit('selectGrid', $event)"
      />
      <div v-if="!preview && heat" class="views layers" role="group" aria-label="网格着色指标">
        <button
          v-for="(name, key) in mapLabels"
          :key="key"
          type="button"
          :aria-pressed="layer === key"
          @click="emit('switchLayer', key)"
        >
          {{ name }}
        </button>
      </div>
      <div v-if="mapError || !heat" class="status">
        <StateView
          v-if="mapError"
          state="error"
          compact
          :message="'地图数据不可用 · ' + mapError"
          @retry="emit('reloadMap')"
        />
        <span v-else class="status-pill" :class="{ error: searchError }">
          {{
            summaryError
              ? '数据不可用'
              : summary && !hasMapParams
                ? '该时段无可用预测'
                : heatPending
                  ? '加载地图…'
                  : '加载地图…'
          }}
        </span>
      </div>
    </div>

    <div class="map-foot">
      <div class="row foot-row">
        <b v-if="grid"
          >{{ selected?.district || district }} {{ selected?.street || street }}　{{ grid }}
          <span v-if="detail" :class="detail.risk">{{ risks[detail.risk] }}</span></b
        >
        <b v-else
          >{{ street || district || '上海市' }}　{{ format(shownCount) }} 个{{
            onlyMissing ? '缺测或异常' : '有桩'
          }}网格</b
        >
        <button v-if="grid || street || district" type="button" @click="emit('focus')">清除定位</button>
        <small v-else-if="!preview">点击网格可定位查看该网格预测详情与图表</small>
      </div>
      <small v-if="detailError" class="error"
        >网格数据不可用 · {{ detailError }}
        <button type="button" @click="emit('reloadDetail')">重试</button></small
      >
      <small v-else-if="detail && layer !== 'load'">
        预测 {{ format(detail.predicted_charge_load_kw, '', 2) }} kW　
        <template v-if="selected?.actual_kw != null && detail.predicted_charge_load_kw != null">
          实测 {{ format(selected.actual_kw, '', 2) }} kW　绝对误差
          {{ format(Math.abs(detail.predicted_charge_load_kw - selected.actual_kw), '', 2) }} kW
        </template>
        <template v-else>缺少有效实测，仅保留预测</template>
      </small>
      <small v-else-if="detail">
        负荷 {{ format(detail.predicted_charge_load_kw, '', 2) }} kW / 容量
        {{ format(detail.capacity_kw) }} kW × {{ format(detail.overload_threshold, 'ratio') }}　 充电车
        {{ format(detail.predicted_charging_veh_count, '', 2) }} / {{ format(detail.pile_count) }} 桩 ×
        {{ format(detail.queue_threshold, 'ratio') }}
      </small>
      <small v-else-if="onlyMissing"
        >仅展示没有有效实测的网格，颜色表示预测功率。点击查看预测值。</small
      >
      <small v-else-if="layer === 'error'"
        >颜色越暖，网格预测与实测相差越大。灰点缺少实测，不计入误差。</small
      >
      <small v-else-if="layer === 'actual'">网格按实测充电负荷着色，灰点缺少有效实测。单位 kW。</small>
      <small
        v-else-if="point?.forecast_total_kw != null && !grid && (active === 0 || blind) && seek == null"
      >
        {{ street || district || '全市' }}预测总量 {{ format(point.forecast_total_kw, '', 2) }} kW　{{
          partial
            ? '其中仅预测 ' + format(point.prediction_only_kw, '', 2) + ' kW，不参与对比'
            : '地图按预测负荷着色'
        }}
      </small>
      <small v-else-if="active > 0 && !blind"
        >本图使用提前 {{ horizon * 15 }} 分钟的预警预测，时间序列固定提前 15 分钟。</small
      >
      <small v-else>地图按预测充电负荷着色 · kW</small>
    </div>
  </section>
</template>

<style scoped>
.map {
  min-width: 0;
  min-height: 0;
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
  overflow: hidden;
  border-radius: var(--radius-md, 10px);
}
.map-head {
  padding: 12px 18px;
  border-bottom: 1px solid var(--line);
  flex-wrap: wrap;
  gap: 8px 14px;
}
.map-head h2 {
  font-size: var(--text-lg, 18px);
  flex-wrap: wrap;
}
.map-head h2 small {
  font-size: var(--text-sm, 13px);
  font-weight: 400;
}
.map-head-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.link,
.missing-filter {
  background: var(--accent-soft);
  color: var(--accent);
  font-size: var(--text-sm, 13px);
  font-weight: 600;
  white-space: nowrap;
}
.missing-filter[aria-pressed='true'] {
  background: var(--accent);
  color: #ffffff;
}
.map-canvas-wrap {
  position: relative;
  min-width: 0;
  min-height: 0;
  display: grid;
}
.views {
  display: flex;
  align-items: center;
  padding: 3px;
  border-radius: var(--radius-sm, 6px);
  background: #eef2ef;
  border: 1px solid var(--line);
  white-space: nowrap;
}
.views button {
  padding: 5px 12px;
  font-size: var(--text-sm, 13px);
  color: var(--ink-sub);
}
.views button[aria-pressed='true'] {
  background: var(--bg-card);
  color: var(--accent);
  font-weight: 600;
  box-shadow: var(--shadow-sm);
}
.views.layers {
  position: absolute;
  top: 15px;
  right: 16px;
  z-index: 2;
  background: rgba(255, 254, 250, 0.94);
  box-shadow: var(--shadow-card);
}
.status {
  position: absolute;
  top: 64px;
  right: 16px;
  z-index: 2;
  max-width: calc(100% - 32px);
}
.status-pill {
  display: inline-block;
  background: var(--bg-card);
  border: 1px solid var(--line);
  border-radius: var(--radius-sm, 6px);
  padding: 6px 12px;
  font-size: var(--text-sm, 13px);
  color: var(--ink-sub);
  box-shadow: var(--shadow-sm);
}
.map-foot {
  display: grid;
  gap: 4px;
  padding: 10px 18px;
  border-top: 1px solid var(--line);
  align-items: center;
  background: var(--bg-card);
}
.foot-row {
  flex-wrap: wrap;
  gap: 8px;
}
.map-foot b {
  font-size: var(--text-base, 14px);
}
.map-foot small {
  font-size: var(--text-sm, 13px);
}
.map-foot span {
  color: var(--risk-ink, var(--dim));
  margin-left: 8px;
}
.overload {
  --risk-ink: var(--danger);
}
.queue {
  --risk-ink: var(--warning);
}
.normal {
  --risk-ink: var(--success);
}
.map-foot button {
  color: var(--accent);
  background: var(--accent-soft);
  font-size: var(--text-sm, 13px);
  font-weight: 600;
}

@media (max-width: 1279px) {
  .map-canvas-wrap {
    min-height: 440px;
  }
}

@media (max-width: 767px) {
  .map-canvas-wrap {
    grid-template-rows: auto minmax(340px, 52dvh);
    min-height: 0;
  }
  .views.layers {
    position: static;
    order: -1;
    justify-self: center;
    margin: 8px 12px 0;
  }
  .status {
    top: 56px;
    right: 12px;
  }
}
</style>
