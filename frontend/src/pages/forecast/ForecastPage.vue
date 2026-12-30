<script setup lang="ts">
import { ref, computed, watch, onActivated, onDeactivated } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { regionParams } from '@/stores/dashboard';
import { request } from '@/api/request';
import { timeLabel, type Heat, type Grid } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import BaseDialog from '@/components/ui/BaseDialog.vue';
import StateView from '@/components/ui/StateView.vue';
import { menu, views, isSpatial, isEvaluation, type View } from './views';
import { type Indicator } from './analysis';
import { heatLayer, type Layer } from './visuals';
import Breakdown from './Breakdown.vue';
import Evaluation from './Evaluation.vue';
import ForecastOverview from './ForecastOverview.vue';
import ForecastMapView from './ForecastMapView.vue';
import ForecastChartView from './ForecastChartView.vue';
import {
  issuance,
  deviation,
  predictionOnly,
  useForecast,
  type Detail,
  type Summary,
  type Series,
  type ForecastAlert,
} from './forecast';

const route = useRoute();
const router = useRouter();
const EXPERIMENT_DATE = '2026-09-07';
const date = ref(EXPERIMENT_DATE);
const first = ref(73);
const daily = ref(false);
const active = ref(0);
const seek = ref<number>();
const district = ref('');
const grid = ref('');
const street = ref('');
const region = computed(() => regionParams(district.value, street.value, grid.value));
const area = computed(() => street.value || district.value);
const search = ref('');
const searchError = ref('');
const revision = ref(0);
const baseline = ref(true);
const view = ref<View>('overview');
const indicator = ref<Indicator>('wape');
const spatial = computed(() => isSpatial(view.value));
const globalView = computed(
  () => isEvaluation(view.value) || view.value === 'districts' || view.value === 'risk',
);

function openView(next: View) {
  searchError.value = '';
  view.value = next;
}
function openDistrict(name: string) {
  focus();
  district.value = name;
  onlyMissing.value = false;
  layer.value = 'error';
  openView('map');
}
function showRisk(index: number) {
  active.value = index;
  layer.value = 'load';
  onlyMissing.value = false;
  openView('map');
}

const layer = ref<Layer>('load');
const breakdown = ref<InstanceType<typeof Breakdown>>();
const evaluation = ref<InstanceType<typeof Evaluation>>();
const onlyMissing = ref(false);
const blind = ref(true);
const modelParams = computed(() => ({ experiment: blind.value ? 'blind' : 'rolling' }));
const implicitMode = computed(() => !['blind', 'rolling'].includes(String(route.query.experiment ?? '')));
function compareMode(frozen: boolean) {
  const chosen = daily.value ? 0 : selectedSlot.value;
  // Invalidate the previous batch immediately, before navigation resolves.
  blind.value = frozen;
  first.value = chosen || 1;
  active.value = 0;
  seek.value = undefined;
  // Make a mode switch shareable and restore it on browser back/forward.
  void router.push({query: {
    ...route.query, experiment: frozen ? 'blind' : 'rolling', date: date.value,
    slot: String(chosen), view: view.value,
    focus: district.value || undefined, street: street.value || undefined, grid: grid.value || undefined,
  }});
}
const methodOpen = ref(false);
const pageActive = ref(true);
let lastSyncedPath = '';

onActivated(() => {
  pageActive.value = true;
});
onDeactivated(() => {
  pageActive.value = false;
  methodOpen.value = false;
});

watch(
  () => route.fullPath,
  () => {
    if (route.name !== 'forecast' && route.path !== '/forecast') {
      lastSyncedPath = '';
      return;
    }
    if (route.fullPath === lastSyncedPath) return;
    lastSyncedPath = route.fullPath;
    layer.value = 'load';
    onlyMissing.value = false;
    const requestedView = String(route.query.view ?? '');
    view.value = Object.hasOwn(views, requestedView) ? (requestedView as View) : 'overview';
    const slot = route.query.slot == null || route.query.slot === '' ? NaN : Number(route.query.slot);
    // Legacy links with a valid window (including all-day slot 0) used rolling.
    const legacyWindow = Number.isInteger(slot) && slot >= 0 && slot <= 96;
    blind.value = implicitMode.value
      ? route.query.source !== 'mock' && !legacyWindow
      : route.query.experiment === 'blind';
    daily.value = slot === 0;
    first.value = daily.value ? 1 : Number.isInteger(slot) && slot >= 1 && slot <= 96 ? slot : 73;
    active.value = 0;
    seek.value = undefined;
    const requested = String(route.query.date || '');
    date.value =
      /^\d{4}-\d{2}-\d{2}$/.test(requested) && Number.isFinite(Date.parse(requested))
        ? requested
        : EXPERIMENT_DATE;
    district.value = String(route.query.focus || '');
    grid.value = String(route.query.grid || '');
    street.value = String(route.query.street || '');
    search.value = grid.value;
    searchError.value = '';
  },
  { immediate: true },
);

const issue = computed(() => issuance(date.value, first.value));
const {
  data: summary,
  pending: summaryPending,
  error: summaryError,
  meta,
  retry: refresh,
} = useForecast<Summary>(
  () => ({
    path: 'overview',
    params: { ...issue.value, ...modelParams.value, ...region.value },
  }),
  pageActive,
);
const metrics = computed(() => summary.value?.metrics);
const target = computed(() => summary.value?.warnings[active.value]);
const horizon = computed(() => target.value?.horizon ?? active.value + 1);
const preview = computed(
  () => !!(meta.value?.placeholder || meta.value?.mode === 'mock' || summary.value?.placeholder),
);

const {
  data: receivedCurve,
  pending: curvePending,
  error: curveError,
  retry: reloadCurve,
  meta: seriesMeta,
} = useForecast<Series>(
  () => ({
    path: 'series',
    params: {
      date: date.value,
      ...region.value,
      ...modelParams.value,
    },
  }),
  pageActive,
);

const batch = () => meta.value?.batch_id;
const mixedBatch = computed(() => {
  if (!receivedCurve.value || !summary.value) return false;
  const curvePreview = !!(seriesMeta.value?.placeholder || seriesMeta.value?.mode === 'mock' || receivedCurve.value.placeholder);
  return curvePreview !== preview.value || (batch() ?? null) !== (seriesMeta.value?.batch_id ?? null);
});
const seriesError = computed(() => mixedBatch.value ? '预测批次与总览不符，请重新加载。' : curveError.value);
const curve = computed(() => mixedBatch.value || summaryError.value || (preview.value && region.value.id)
  ? null : receivedCurve.value);

const selectedSlot = computed(
  () => seek.value ?? (target.value?.target_date === date.value ? target.value.target_slot : first.value),
);
const point = computed(() =>
  preview.value && grid.value ? undefined : curve.value?.points.find((p) => p.slot === selectedSlot.value),
);
const diff = computed(() => deviation(point.value));
const unpaired = computed(() => predictionOnly(point.value));
const partial = computed(
  () =>
    point.value?.valid_count != null &&
    point.value.expected_count != null &&
    point.value.valid_count < point.value.expected_count,
);
const hasBaseline = computed(() => !!curve.value?.points.some((p) => p.baseline_kw != null));

const mapParams = computed(() => {
  const item = target.value;
  if (
    !item ||
    item.target_date !== date.value ||
    (item.risk === 'missing' && !item.overload_count && !item.queue_count && !item.missing_count)
  )
    return;
  return {
    date: item.target_date,
    target_slot: item.target_slot,
    horizon: horizon.value,
    ...modelParams.value,
  };
});

const {
  data: heat,
  pending: heatPending,
  error: mapError,
  retry: reloadMap,
} = useForecast<Heat>(
  () =>
    spatial.value && mapParams.value
      ? {
          path: 'heatmap',
          params: { ...mapParams.value, metric: 'predicted_charge_load_kw' },
        }
      : undefined,
  pageActive,
  batch,
);

const mapped = computed(() => (heat.value ? heatLayer(heat.value, layer.value) : null));
const filtered = computed(() => {
  const h = mapped.value;
  if (!onlyMissing.value || !h) return h;
  return { ...h, points: h.points.filter((p) => p.prediction_only) };
});

function toggleMissing() {
  layer.value = 'load';
  onlyMissing.value = !onlyMissing.value;
  focus();
}
function switchLayer(next: Layer) {
  if (next !== 'load') onlyMissing.value = false;
  layer.value = next;
}
const selected = computed(() =>
  grid.value ? heat.value?.points.find((p) => p.grid_id === grid.value) : undefined,
);
watch(selected, (pt) => {
  if (pt && !pt.prediction_only) onlyMissing.value = false;
});
const shownCount = computed(() => filtered.value?.points.filter(p =>
  (!district.value || p.district === district.value) && (!street.value || p.street === street.value),
).length);

const {
  data: detail,
  error: detailError,
  retry: reloadDetail,
} = useForecast<Detail>(
  () =>
    view.value === 'map' && mapParams.value && grid.value && !preview.value
      ? {
          path: 'grid/' + encodeURIComponent(grid.value),
          params: mapParams.value,
        }
      : undefined,
  pageActive,
  batch,
);

const stamp = computed(() => {
  const time = meta.value?.generated_at;
  if (!time || !Number.isFinite(Date.parse(time))) return '';
  return new Date(time).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
  });
});
const improvement = computed(() => metrics.value?.relative_improvement);

function choose(slot: number) {
  if (slot < 1 || slot > 96) return;
  active.value = 0;
  first.value = slot;
  seek.value = undefined;
}
function selectGrid(item: Grid) {
  if (preview.value) return;
  searchError.value = '';
  search.value = grid.value = item.grid_id;
  district.value = item.district;
  street.value = item.street;
}
function focus(name = '') {
  grid.value = '';
  street.value = '';
  search.value = '';
  searchError.value = '';
  district.value = name === district.value ? '' : name;
}

const searching = ref(false);
async function findGrid() {
  const id = search.value.trim();
  if (!id) {
    focus();
    return;
  }
  if (!/^\d+_\d+$/.test(id)) {
    searchError.value = '网格编号格式如 125_120';
    return;
  }
  const params = mapParams.value;
  if (!params || searching.value) return;
  searching.value = true;
  try {
    const row =
      heat.value?.points.find((p) => p.grid_id === id) ??
      (await request<Detail>('/forecast/grid/' + encodeURIComponent(id), params)).data;
    if (params !== mapParams.value || search.value.trim() !== id) return;
    if (!row) throw Error('该网格未返回结果');
    onlyMissing.value = false;
    selectGrid(row);
    if (globalView.value) openView('overview');
  } catch (e) {
    if (search.value.trim() === id) searchError.value = (e as Error).message;
  } finally {
    searching.value = false;
  }
}

function locate(alert: ForecastAlert) {
  const index = summary.value?.warnings.findIndex(
    (w) => w.target_date === alert.target_date && w.target_slot === alert.target_slot,
  );
  if (index == null || index < 0) return;
  onlyMissing.value = false;
  active.value = index;
  layer.value = 'load';
  selectGrid(alert);
  openView('map');
}
function rulesChanged() {
  revision.value++;
  refresh();
}
async function exportCombinedChart() {
  if (!curve.value?.points.length) return;
  const { downloadChart } = await import('./exportChart');
  downloadChart({
    points: curve.value.points,
    date: date.value,
    grid: grid.value,
    area: area.value,
    blind: blind.value,
  });
}
</script>

<template>
  <main id="main-content" tabindex="-1" class="forecast">
    <div class="forecast-head row">
      <div class="title">
        <h1>充电负荷预测</h1>
        <div class="mode" v-if="!preview" role="group" aria-label="预测方式">
          <button type="button" :aria-pressed="blind" @click="compareMode(true)">整日盲测</button>
          <button type="button" :aria-pressed="!blind" @click="compareMode(false)">15 分钟滚动</button>
        </div>
        <small v-if="implicitMode && !preview" class="mode-default">
          未指定模式，默认{{ blind ? '整日盲测' : '15 分钟滚动' }}
        </small>
        <small v-if="preview || seriesMeta?.placeholder" class="error"
          >placeholder · 本地基线演示，仅供预览</small
        >
        <small v-else-if="summary" class="model-tag">{{
          summary.model_name.includes('lightgbm') ? 'LightGBM' : summary.model_name
        }}</small>
      </div>
      <div class="timeline" v-if="date === EXPERIMENT_DATE && !preview">
        <span>09.01 历史特征</span><Icon name="arrow" :size="15" /> <span>09.02–04 训练</span
        ><Icon name="arrow" :size="15" /> <span>09.05–06 验证</span><Icon name="arrow" :size="15" />
        <b>09.07 实验集</b>
      </div>
      <div class="info">
        <small v-if="stamp" :class="{ error: meta?.stale || seriesMeta?.stale }"
          >{{ meta?.stale || seriesMeta?.stale ? '数据已过期' : '查询时间' }} {{ stamp }}</small
        >
        <button type="button" @click="methodOpen = true">
          <Icon name="help" :size="17" />回测说明
        </button>
        <button
          v-if="!preview && !seriesMeta?.placeholder"
          type="button"
          :disabled="!curve?.points.length || !summary"
          title="导出 3200 × 1800 的柱状图和偏差热力图"
          @click="exportCombinedChart"
        >
          <Icon name="save" :size="16" />导出组合图
        </button>
        <button
          v-if="!preview"
          type="button"
          :disabled="!curve?.points.length || !summary"
          @click="breakdown?.open()"
        >
          逐时明细
        </button>
      </div>
    </div>

    <StateView
      v-if="date !== EXPERIMENT_DATE"
      state="empty"
      :message="'当前实验集只覆盖 ' + EXPERIMENT_DATE + '，' + date + ' 暂无回测结果。'"
      class="notice"
    >
      <template #action>
        <button
          type="button"
          class="primary"
          @click="
            date = EXPERIMENT_DATE;
            choose(73);
          "
        >
          查看实验日
        </button>
      </template>
    </StateView>

    <div v-else class="workspace">
      <nav class="panel chart-menu" aria-label="预测结果视图">
        <div v-for="group in menu" :key="group.title" class="menu-group">
          <span>{{ group.title }}</span>
          <button
            v-for="id in group.items"
            :key="id"
            type="button"
            :data-view="id"
            :aria-current="view === id ? 'page' : undefined"
            @click="openView(id)"
          >
            <Icon :name="views[id].icon" :size="18" />
            <span class="menu-label">{{ views[id].name }}</span>
            <Icon v-if="view === id" class="menu-arrow" name="arrow" :size="15" />
          </button>
        </div>
      </nav>

      <div class="work">
        <div class="panel controls row">
          <div class="scope">
            <Icon name="pin" :size="19" />
            <strong>{{ grid ? '网格 ' + grid : district + street || '上海全市' }}</strong>
            <button type="button" class="link" v-if="region.id" @click="focus()">返回全市</button>
            <form v-if="!preview" class="search" @submit.prevent="findGrid">
              <input
                type="search"
                v-model="search"
                placeholder="输入网格编号"
                aria-label="网格编号"
                @input="searchError = ''"
              />
              <button type="submit" :disabled="!mapParams || searching" aria-label="定位网格">
                <Icon name="search" :size="17" />
              </button>
            </form>
            <div class="search-error error" v-if="searchError" role="alert">{{ searchError }}</div>
          </div>

          <div class="time">
            <small>{{ date }}{{ daily ? ' · 全天序列' : '' }}</small><b>{{ timeLabel(selectedSlot) }}</b>
          </div>

          <div class="scrub">
            <button
              type="button"
              aria-label="上一时段"
              :disabled="selectedSlot === 1"
              @click="choose(selectedSlot - 1)"
            >
              <Icon name="back" :size="17" />
            </button>
            <input
              type="range"
              aria-label="回测目标时段"
              :aria-valuetext="timeLabel(selectedSlot)"
              min="1"
              max="96"
              step="1"
              :value="selectedSlot"
              @input="seek = Number(($event.target as HTMLInputElement).value)"
              @change="choose(Number(($event.target as HTMLInputElement).value))"
            />
            <button
              type="button"
              aria-label="下一时段"
              :disabled="selectedSlot === 96"
              @click="choose(selectedSlot + 1)"
            >
              <Icon name="arrow" :size="17" />
            </button>
          </div>

          <small class="time-note">15 分钟 / 格</small>
        </div>

        <ForecastOverview
          v-if="view === 'overview'"
          :date="date"
          :first="first"
          :region="region"
          :batch="batch()"
          :grid="grid"
          :blind="blind"
          :preview="preview"
          :revision="revision"
          :active="active"
          :issue="issue"
          :summary="summary"
          :summary-pending="summaryPending"
          :summary-error="summaryError"
          :metrics="metrics"
          :improvement="improvement"
          :target="target"
          :curve="curve"
          :curve-pending="curvePending"
          :series-error="seriesError"
          :point="point"
          :diff="diff"
          :unpaired="unpaired"
          :partial="partial"
          @open-view="openView"
          @open-evaluation="evaluation?.open()"
          @show-risk="showRisk"
          @locate="locate"
          @focus="focus()"
          @reload-curve="reloadCurve"
          @refresh-summary="refresh"
          @rules-changed="rulesChanged"
        />

        <ForecastMapView
          v-else-if="view === 'map'"
          :grid="grid"
          :district="district"
          :street="street"
          :blind="blind"
          :preview="preview"
          :active="active"
          :seek="seek"
          :horizon="horizon"
          :layer="layer"
          :only-missing="onlyMissing"
          :has-map-params="!!mapParams"
          :target="target"
          :summary="summary"
          :summary-error="summaryError"
          :heat="heat"
          :filtered="filtered"
          :heat-pending="heatPending"
          :map-error="mapError"
          :selected="selected"
          :shown-count="shownCount"
          :detail="detail"
          :detail-error="detailError"
          :point="point"
          :partial="partial"
          :search-error="searchError"
          @open-view="openView"
          @toggle-missing="toggleMissing"
          @switch-layer="switchLayer"
          @focus="focus($event)"
          @select-grid="selectGrid"
          @reload-map="reloadMap"
          @reload-detail="reloadDetail"
        />

        <ForecastChartView
          :area="area"
          v-else
          :view="view"
          :grid="grid"
          :blind="blind"
          :preview="preview"
          :spatial="spatial"
          :global-view="globalView"
          :horizon="horizon"
          :selected-slot="selectedSlot"
          :baseline="baseline"
          :has-baseline="hasBaseline"
          :indicator="indicator"
          :curve="curve"
          :curve-pending="curvePending"
          :series-error="seriesError"
          :point="point"
          :diff="diff"
          :unpaired="unpaired"
          :partial="partial"
          :summary="summary"
          :summary-pending="summaryPending"
          :summary-error="summaryError"
          :metrics="metrics"
          :target="target"
          :heat="heat"
          :heat-pending="heatPending"
          :map-error="mapError"
          :has-map-params="!!mapParams"
          @open-view="openView"
          @toggle-baseline="baseline = !baseline"
          @update-indicator="indicator = $event"
          @choose="choose"
          @district="openDistrict"
          @focus="focus()"
          @refresh-summary="refresh"
          @reload-map="reloadMap"
          @reload-curve="reloadCurve"
        />
      </div>
    </div>

    <Evaluation ref="evaluation" :summary="summary" :blind="blind" />
    <Breakdown
      ref="breakdown"
      :grid="grid || area"
      :date="date"
      :points="curve?.points || []"
      :model="curve?.model_name ?? ''"
      :blind="blind"
      :slot="selectedSlot"
      @choose="choose"
    />

    <BaseDialog :open="methodOpen" title="历史回测说明" width="760px" @close="methodOpen = false">
      <div class="method-body">
        <p v-if="preview">placeholder · 当前是历史同段均值演示，不能用作正式模型的评估结果。</p>
        <p v-else>
          将原始数据按有桩网格和 15 分钟时间窗对齐。9 月 1 日提供历史数据，9 月 2–4
          日用历史负荷、车流、平均荷电状态、分桩型占用、光伏和站点功率等特征训练
          LightGBM。充电车数使用岭回归单独预测。9 月 5–6 日用于验证和校准误差带。
        </p>
        <p v-if="!preview">
          整日盲测在读取 9 月 7 日实测前一次生成 96 个时段的预测。滚动预测每隔 15
          分钟发布一次，只使用当时已结束的窗口，分别预测未来 15、30、45、60 分钟。滚动曲线与评估采用提前 15
          分钟的结果。
        </p>
        <p>
          左侧菜单每次展示一张图，切换时保留时间和网格。柱状图按小时对比平均功率，优先取预测与实测均有效的 15
          分钟时段。整小时没有实测时只显示预测柱。热力图以小时为列、分钟为行，蓝色代表低估，橙色代表高估，斜纹代表没有可比数据。点击柱子定位到整点，点击热力格定位到对应时段。
        </p>
        <p>
          红色区域为 17:00–20:00
          平台故障窗口。实测缺失、带质量标记或桩型功率异常时只显示预测，不填零。全市曲线只对比同一批网格。误差带用验证期同范围残差估计，周末和工作日分布不同，实际值可能越界。
        </p>
        <p>
          偏差为预测值减实测值，正数表示高估。相对误差取绝对值，即绝对误差除以实测值的绝对值。缺测不计分，实测为零时不计算相对误差。
        </p>
        <p>
          网格 WAPE 逐格计分，全市曲线 WAPE
          先按时段求和，网格间的高估与低估可相互抵消。基线取训练期同一网格同一时段的均值。WAPE
          为绝对误差之和除以实测之和，MAE 为平均绝对误差，RMSE 为均方根误差，均越低越好。
        </p>
        <p v-if="curve?.band_method">{{ curve.band_method }}</p>
        <small class="dim">{{ summary?.model_name }}　{{ summary?.evaluation_scope }}</small>
      </div>
    </BaseDialog>
  </main>
</template>

<style scoped>
.forecast {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  gap: 12px;
  padding: 10px 20px 18px;
  background: var(--bg-surface);
  min-height: 0;
  height: 100%;
  overflow: hidden;
}
.forecast:focus {
  outline: none;
}
.forecast-head {
  flex-wrap: wrap;
  gap: 10px 16px;
  min-width: 0;
}
.forecast-head > div {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 14px;
}
h1 {
  font-size: var(--text-xl, clamp(20px, 1.5vw, 26px));
  letter-spacing: 0.4px;
}
.forecast-head small {
  font-size: var(--text-sm, 13px);
}
.model-tag {
  border-radius: var(--radius-sm, 6px);
  padding: 4px 10px;
  color: var(--accent);
  background: var(--accent-soft);
  font-weight: 600;
}
.mode {
  display: flex;
  padding: 3px;
  border: 1px solid var(--line);
  background: var(--bg-subtle);
  border-radius: var(--radius-sm, 6px);
  font-size: var(--text-sm, 13px);
}
.mode button {
  padding: 5px 11px;
}
.mode button[aria-pressed='true'] {
  background: var(--accent);
  color: #ffffff;
  font-weight: 600;
}
.info button {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid var(--line);
  background: var(--bg-card);
  color: var(--accent);
  font-size: var(--text-sm, 13px);
}
.timeline {
  color: var(--dim);
  font-size: var(--text-sm, 13px);
  gap: 6px;
}
.timeline b {
  color: var(--accent);
}
.timeline svg {
  color: #91a79d;
}

.workspace {
  display: grid;
  grid-template-columns: 218px minmax(0, 1fr);
  gap: 16px;
  min-height: 0;
  min-width: 0;
}
.chart-menu {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  gap: 10px;
  padding: 12px 10px 14px;
  overflow-y: auto;
  border-radius: var(--radius-md, 10px);
}
.menu-group {
  display: grid;
  gap: 2px;
}
.menu-group > span {
  padding: 5px 12px 4px;
  color: var(--dim);
  font-size: var(--text-xs, 12px);
  letter-spacing: 1.2px;
}
.chart-menu button {
  display: flex;
  align-items: center;
  gap: 10px;
  text-align: left;
  position: relative;
  min-height: 38px;
  font-size: var(--text-base, 14px);
  color: var(--ink-sub);
  padding: 7px 12px;
  border-radius: var(--radius-sm, 6px);
}
.chart-menu button svg {
  color: #5b8280;
  flex-shrink: 0;
}
.chart-menu button[aria-current] {
  background: var(--accent);
  color: #ffffff;
  font-weight: 600;
}
.chart-menu button[aria-current] svg {
  color: #ffffff;
}
.menu-arrow {
  margin-left: auto;
}
.work {
  display: grid;
  min-width: 0;
  min-height: 0;
  gap: 14px;
  grid-template-rows: auto minmax(0, 1fr);
}
.controls {
  padding: 10px 18px;
  gap: 10px 18px;
  flex-wrap: wrap;
  border-radius: var(--radius-md, 10px);
}
.scope,
.time,
.scrub {
  display: flex;
  align-items: center;
  gap: 8px;
}
.scope {
  position: relative;
  flex-wrap: wrap;
  font-size: var(--text-md, 15px);
}
.scope > svg {
  color: var(--accent);
  flex-shrink: 0;
}
.search {
  display: flex;
  align-items: center;
  border: 1px solid var(--line);
  border-radius: var(--radius-sm, 6px);
  background: var(--bg-rail);
}
.search input {
  width: 142px;
  background: transparent;
  border: 0;
  font-size: var(--text-sm, 13px);
  padding: 6px 0 6px 10px;
}
.search button {
  color: var(--accent);
  padding: 6px 9px;
}
.search-error {
  position: absolute;
  left: 0;
  top: calc(100% + 6px);
  z-index: 4;
  padding: 7px 12px;
  background: #fff5ec;
  border: 1px solid #efd8ba;
  border-radius: var(--radius-sm, 6px);
  font-size: var(--text-sm, 13px);
}
.time {
  padding-left: 18px;
  border-left: 1px solid var(--line);
  gap: 10px;
}
.time b {
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  font-size: clamp(19px, 1.4vw, 24px);
  color: var(--accent);
}
.time small,
.time-note {
  font-size: var(--text-sm, 13px);
}
.scrub {
  flex: 1 1 200px;
  min-width: 170px;
  gap: 6px;
}
.scrub input {
  flex: 1;
  min-width: 90px;
  accent-color: var(--accent);
  height: 22px;
}
.scrub button {
  color: var(--accent);
  padding: 6px;
}
.scrub button:disabled {
  opacity: 0.35;
}
.link {
  background: var(--accent-soft);
  color: var(--accent);
  font-size: var(--text-sm, 13px);
  font-weight: 600;
  white-space: nowrap;
}
.notice {
  min-height: 240px;
}
.method-body p {
  font-size: var(--text-base, 14px);
  line-height: 1.75;
  color: var(--ink-sub);
  margin: 0 0 12px;
}

@media (max-width: 1279px) {
  .forecast {
    height: auto;
    overflow: visible;
    padding: 12px 16px 22px;
  }
  .workspace {
    grid-template-columns: minmax(0, 1fr);
    gap: 12px;
  }
  .chart-menu {
    flex-direction: row;
    flex-wrap: wrap;
    justify-content: flex-start;
    align-items: center;
    overflow-x: visible;
    gap: 6px 8px;
    padding: 10px 12px;
  }
  .menu-group {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 5px;
    flex-shrink: 0;
  }
  .menu-group + .menu-group {
    padding-left: 8px;
    border-left: 1px solid var(--line);
  }
  .menu-group > span {
    padding: 0 4px 0 0;
    white-space: nowrap;
    letter-spacing: 0.4px;
  }
  .chart-menu button {
    min-height: 32px;
    padding: 4px 10px;
    font-size: var(--text-sm, 13px);
    border-radius: var(--radius-pill, 999px);
    white-space: nowrap;
    flex-shrink: 0;
    gap: 5px;
    border: 1px solid var(--border-hairline);
    background: var(--bg-rail);
  }
  .menu-arrow {
    display: none;
  }
}

@media (max-width: 767px) {
  .chart-menu {
    flex-wrap: nowrap;
    overflow-x: auto;
    scrollbar-width: thin;
  }
  .menu-group {
    flex-wrap: nowrap;
  }
  .forecast {
    padding: 10px 12px 20px;
    gap: 10px;
  }
  .controls {
    padding: 12px 14px;
    gap: 10px;
  }
  .scope {
    flex: 1 1 100%;
  }
  .search {
    flex: 1 1 150px;
  }
  .search input {
    width: 100%;
    min-width: 0;
  }
  .time {
    padding-left: 0;
    border-left: 0;
  }
  .scrub {
    flex: 1 1 100%;
    order: 4;
  }
}
</style>
