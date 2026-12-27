<script setup lang="ts">
import { ref, computed, watch } from 'vue';
import ForecastAnalysis from './ForecastAnalysis.vue';
import { menu, views, isSpatial, isEvaluation, type View } from './views';
import { indicators, type Indicator } from './analysis';
import { request } from '@/api/request';
import { useRoute } from 'vue-router';
import { format, timeLabel, type Heat, type Grid } from '@/api/models';
import Breakdown from './Breakdown.vue';
import Evaluation from './Evaluation.vue';
import ForecastCurve from './ForecastCurve.vue';
import ForecastVisuals from './ForecastVisuals.vue';
import { downloadChart } from './exportChart';
import { heatLayer, mapLabels, type Layer } from './visuals';
import ForecastRules from './ForecastRules.vue';
import ForecastAlerts from './ForecastAlerts.vue';
import ShanghaiMap from '@/components/map/ShanghaiMap.vue';
import Icon from '@/components/layout/Icon.vue';
import {
  risks,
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
const experiment = '2026-09-07';
const date = ref(experiment);
const first = ref(73);
const active = ref(0);
const seek = ref<number>();
const district = ref('');
const grid = ref('');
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
const modelParams = computed(() => (blind.value ? { experiment: 'blind' } : {}));
function compareMode(frozen: boolean) {
  const chosen = selectedSlot.value;
  blind.value = frozen;
  first.value = chosen;
  active.value = 0;
  seek.value = undefined;
}
const method = ref<HTMLDialogElement>();
watch(
  () => route.fullPath,
  () => {
    const requestedView = String(route.query.view ?? '');
    view.value = Object.hasOwn(views, requestedView) ? (requestedView as View) : 'overview';
    const slot = Number(route.query.slot);
    blind.value =
      route.query.experiment === 'blind' ||
      (route.query.experiment !== 'rolling' && route.query.source !== 'mock' && !slot);
    first.value = Number.isInteger(slot) && slot >= 1 && slot <= 96 ? slot : 73;
    active.value = 0;
    seek.value = undefined;
    const requested = String(route.query.date || '');
    date.value =
      /^\d{4}-\d{2}-\d{2}$/.test(requested) && Number.isFinite(Date.parse(requested))
        ? requested
        : experiment;
    district.value = String(route.query.focus || '');
    grid.value = String(route.query.grid || '');
    search.value = grid.value;
    searchError.value = '';
  },
  { immediate: true },
);
const issue = computed(() => issuance(date.value, first.value));
const {
  data: summary,
  error: summaryError,
  meta,
  retry: refresh,
} = useForecast<Summary>(() => ({
  path: 'overview',
  params: { ...issue.value, ...modelParams.value },
}));
const metrics = computed(() => summary.value?.metrics);
const target = computed(() => summary.value?.warnings[active.value]);
const horizon = computed(() => target.value?.horizon ?? active.value + 1);
const preview = computed(
  () => !!(meta.value?.placeholder || meta.value?.mode === 'mock' || summary.value?.placeholder),
);
const {
  data: curve,
  error: seriesError,
  retry: reloadCurve,
  meta: seriesMeta,
} = useForecast<Series>(() => ({
  path: 'series',
  params: {
    date: date.value,
    scope: grid.value ? 'grid' : 'city',
    id: grid.value || undefined,
    ...modelParams.value,
  },
}));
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
const hasBaseline = computed(() => curve.value?.points.some((p) => p.baseline_kw != null));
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
  error: mapError,
  retry: reloadMap,
} = useForecast<Heat>(() =>
  spatial.value && mapParams.value
    ? {
        path: 'heatmap',
        params: { ...mapParams.value, metric: 'predicted_charge_load_kw' },
      }
    : undefined,
);
const mapped = computed(() => heat.value && heatLayer(heat.value, layer.value));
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
watch(selected, (point) => {
  if (point && !point.prediction_only) onlyMissing.value = false;
});
const shownCount = computed(() =>
  district.value
    ? filtered.value?.points.filter((p) => p.district === district.value).length
    : filtered.value?.points.length,
);
const {
  data: detail,
  error: detailError,
  retry: reloadDetail,
} = useForecast<Detail>(() =>
  view.value === 'map' && mapParams.value && grid.value && !preview.value
    ? {
        path: 'grid/' + encodeURIComponent(grid.value),
        params: mapParams.value,
      }
    : undefined,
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
}
function focus(name = '') {
  grid.value = '';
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
</script>
<template>
  <main class="forecast">
    <header class="row">
      <div class="title">
        <h1>充电负荷预测</h1>
        <div class="mode" v-if="!preview" aria-label="预测方式">
          <button :aria-pressed="blind" @click="compareMode(true)">整日盲测</button>
          <button :aria-pressed="!blind" @click="compareMode(false)">15 分钟滚动</button>
        </div>
        <small v-if="preview || seriesMeta?.placeholder" class="error"
          >placeholder · 本地基线演示，仅供预览</small
        >
        <small v-else-if="summary">{{
          summary.model_name.includes('lightgbm') ? 'LightGBM' : summary.model_name
        }}</small>
      </div>
      <div class="timeline" v-if="date === experiment && !preview">
        <span>09.01 历史特征</span><Icon name="arrow" :size="17" /> <span>09.02–04 训练</span
        ><Icon name="arrow" :size="17" /> <span>09.05–06 验证</span><Icon name="arrow" :size="17" />
        <b>09.07 实验集</b>
      </div>
      <div class="info">
        <small v-if="stamp" :class="{ error: meta?.stale || seriesMeta?.stale }"
          >{{ meta?.stale || seriesMeta?.stale ? '数据已过期' : '查询时间' }} {{ stamp }}</small
        >
        <button @click="method?.showModal()"><Icon name="help" :size="18" />回测说明</button>
        <button
          v-if="!preview && !seriesMeta?.placeholder"
          :disabled="!curve?.points.length || !summary"
          title="导出 3200 × 1800 的柱状图和偏差热力图"
          @click="curve && downloadChart({ points: curve.points, date, grid, blind })"
        >
          <Icon name="save" :size="17" />导出组合图
        </button>
        <button v-if="!preview" :disabled="!curve?.points.length || !summary" @click="breakdown?.open()">
          逐时明细
        </button>
      </div>
    </header>
    <div v-if="date !== experiment" class="notice center-state">
      当前实验集只覆盖 {{ experiment }}，{{ date }} 暂无回测结果。
      <button
        @click="
          date = experiment;
          choose(73);
        "
      >
        查看实验日
      </button>
    </div>
    <div v-else class="workspace">
      <nav class="panel chart-menu" aria-label="预测结果视图">
        <div v-for="group in menu" :key="group.title">
          <span>{{ group.title }}</span>
          <button
            v-for="id in group.items"
            :key="id"
            :data-view="id"
            :aria-current="view === id ? 'page' : undefined"
            @click="openView(id)"
          >
            <Icon :name="views[id].icon" :size="21" />{{ views[id].name
            }}<Icon v-if="view === id" name="arrow" :size="17" />
          </button>
        </div>
      </nav>
      <div class="work">
        <div class="panel controls row">
          <div class="scope">
            <Icon name="pin" :size="21" />
            <strong>{{ grid ? '网格 ' + grid : '上海全市' }}</strong>
            <button class="link" v-if="grid" @click="focus()">返回全市</button>
            <form v-if="!preview" class="search" @submit.prevent="findGrid">
              <input
                type="search"
                v-model="search"
                placeholder="输入网格编号"
                aria-label="网格编号"
                @input="searchError = ''"
              />
              <button :disabled="!mapParams || searching" aria-label="定位网格">
                <Icon name="search" :size="19" />
              </button>
            </form>

            <div class="search-error error" v-if="searchError">{{ searchError }}</div>
          </div>
          <div class="time">
            <small>{{ date }}</small><b>{{ timeLabel(selectedSlot) }}</b>
          </div>
          <div class="scrub">
            <button aria-label="上一时段" :disabled="selectedSlot === 1" @click="choose(selectedSlot - 1)">
              <Icon name="back" :size="19" />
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
            <button aria-label="下一时段" :disabled="selectedSlot === 96" @click="choose(selectedSlot + 1)">
              <Icon name="arrow" :size="19" />
            </button>
          </div>

          <small class="time-note">15 分钟 / 格</small>
        </div>
        <div class="overview" v-if="view === 'overview'">
          <section class="panel current-values">
            <div class="row">
              <h2>
                当前时段
                <small
                  >{{ grid ? '网格 ' + grid : '全市' }} ·
                  {{ blind && !preview ? '整日盲测' : '提前 15 分钟' }} · kW</small
                >
              </h2>
              <div class="actions">
                <button class="link" @click="openView('line')">
                  查看趋势 <Icon name="forecast" :size="18" />
                </button>
                <button class="link" @click="openView('map')">查看地图 <Icon name="pin" :size="18" /></button>
              </div>
            </div>
            <div v-if="seriesError" class="center-state error">
              对比数据不可用 · {{ seriesError }}<button @click="reloadCurve">重试</button>
            </div>
            <div v-else-if="preview && grid" class="center-state dim">
              演示模式仅提供全市数据<button @click="focus()">查看全市</button>
            </div>
            <div v-else-if="!point" class="center-state dim">
              {{ curve ? '当前时段暂无结果' : '正在读取回测数据…' }}
            </div>
            <template v-else>
              <div class="readings" :class="{ unpaired }">
                <div>
                  <small>预测负荷{{ partial && !grid ? ' · 配对小计' : '' }}</small
                  ><b>{{ format(point.predicted_kw, '', 2) }}</b>
                </div>
                <div v-if="unpaired" class="only">
                  <b>仅预测</b>缺少有效实测，保留预测和预警，不参与误差计算。
                </div>
                <template v-else>
                  <div>
                    <small>实测负荷{{ partial && !grid ? ' · 配对小计' : '' }}</small
                    ><b>{{ format(point.actual_kw, '', 2) }}</b>
                  </div>
                  <div>
                    <small>偏差 · 预测减实测</small
                    ><b :class="{ positive: (diff.signed ?? 0) > 0 }"
                      >{{ diff.signed != null && diff.signed > 0 ? '+' : ''
                      }}{{ format(diff.signed, '', 2) }}</b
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
                  >全市预测总量 <b>{{ format(point.forecast_total_kw, '', 2) }} kW</b></span
                >
                <span v-if="point.lower_kw != null && point.upper_kw != null" :title="curve?.band_method"
                  >预测区间 <b>{{ format(point.lower_kw) }} – {{ format(point.upper_kw) }} kW</b></span
                >
                <span v-if="point.actual_kw === 0">实测为零，相对误差无定义</span>
                <span v-if="point.valid_count != null"
                  >有效配对
                  <b>{{ format(point.valid_count) }} / {{ format(point.expected_count) }}</b> 格</span
                >
                <span v-if="partial" class="caution"
                  >仅预测 {{ format(point.prediction_only_count) }} 格，未计入对比</span
                >
              </div>
            </template>
          </section>
          <section class="panel evaluation">
            <div class="row">
              <h2>
                全日评估
                <small>全市 · {{ blind && !preview ? '整日盲测' : '单步预测' }} · 误差越低越好</small>
              </h2>
              <small v-if="metrics"
                >有效配对 {{ format(metrics.valid_count) }}　·　仅预测
                {{ format(metrics.prediction_only_count) }} 个网格时段</small
              >
              <button class="analyze" v-if="metrics?.benchmarks" @click="evaluation?.open()">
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
                <small>{{ improvement != null && improvement < 0 ? '较基线上升' : '较基线降低' }}</small><b
                  :class="{ error: improvement != null && improvement < 0 }"
                  >{{ format(improvement != null ? Math.abs(improvement) : null, 'ratio') }}</b
                >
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
            <div v-else class="dim">
              {{ summaryError ? '评估数据不可用' : '读取评估中…' }}
            </div>
          </section>
          <div class="bottom">
            <section class="panel risk">
              <div class="row">
                <h2>
                  {{ blind && !preview ? '所选一小时风险' : '未来一小时风险' }}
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
              <div v-if="summaryError" class="center-state error">
                预警数据不可用 · {{ summaryError }}
                <button @click="refresh">重试</button>
              </div>
              <div v-else-if="summary" class="windows">
                <button
                  v-for="(w, i) in summary.warnings"
                  :key="w.target_slot"
                  :class="w.risk"
                  :aria-pressed="active === i"
                  :disabled="w.target_date !== date"
                  @click="showRisk(i)"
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
              <div v-else class="center-state dim">读取预警中…</div>
              <ForecastRules v-if="!preview && summary" :issue="issue" @changed="rulesChanged" />
              <small v-else-if="preview">本地演示仅供查看风险分布，无法调整阈值。</small>
            </section>
            <ForecastAlerts
              v-if="summary"
              :date="date"
              :from-slot="first"
              :preview="preview"
              :blind="blind"
              :version="revision"
              :grid="grid"
              :target="target?.target_slot"
              @locate="locate"
            />
            <div v-else class="panel center-state dim">
              {{ summaryError ? '告警数据不可用' : '读取告警中…' }}
            </div>
          </div>
        </div>
        <section v-else-if="view === 'map'" class="panel map">
          <div class="row">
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
            <button class="missing-filter" v-if="!preview" :aria-pressed="onlyMissing" @click="toggleMissing">
              仅看缺测
            </button>
            <button class="link" @click="openView('overview')">返回总览</button>
          </div>
          <ShanghaiMap
            immersive
            :heat="filtered || null"
            :scale-max="filtered?.color_domain.max || 0"
            :district="district"
            street=""
            :selected="selected"
            @district="focus"
            @grid="selectGrid"
          />
          <div v-if="!preview && heat" class="views layers" role="group" aria-label="网格着色指标">
            <button
              v-for="(name, key) in mapLabels"
              :key="key"
              :aria-pressed="layer === key"
              @click="switchLayer(key)"
            >
              {{ name }}
            </button>
          </div>
          <div v-if="mapError || !heat" class="status" :class="{ error: mapError || searchError }">
            {{
              mapError
                ? '地图数据不可用 · ' + mapError
                : summaryError
                  ? '数据不可用'
                  : summary && !mapParams
                    ? '该时段无可用预测'
                    : '加载地图…'
            }}
            <button v-if="mapError" @click="reloadMap">重试</button>
          </div>
          <div class="map-foot">
            <div class="row">
              <b v-if="grid"
                >{{ selected?.district || district }} {{ selected?.street }}　{{ grid }}
                <span v-if="detail" :class="detail.risk">{{ risks[detail.risk] }}</span></b
              >
              <b v-else
                >{{ district || '上海市' }}　{{ format(shownCount) }} 个{{
                  onlyMissing ? '缺测或异常' : '有桩'
                }}网格</b
              >
              <button v-if="grid || district" @click="focus()">清除定位</button>
              <small v-else-if="!preview">点击网格后可切换左侧图表查看该网格</small>
            </div>
            <small v-if="detailError" class="error"
              >网格数据不可用 · {{ detailError }} <button @click="reloadDetail">重试</button></small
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
              全市预测总量 {{ format(point.forecast_total_kw, '', 2) }} kW　{{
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

        <section v-else class="panel result-chart" :data-chart="view">
          <div class="row">
            <h2>
              {{ views[view].name }}
              <small
                >{{ globalView ? '上海全市' : grid ? '网格 ' + grid : '上海全市' }} ·
                {{ blind && !preview ? '整日盲测' : '提前 ' + (spatial ? horizon * 15 : 15) + ' 分钟' }}
                {{ spatial ? ' · ' + timeLabel(selectedSlot) : '' }}
              </small>
            </h2>
            <div v-if="view === 'line'" class="key">
              <span>预测</span><span>实测</span>
              <button v-if="hasBaseline" :aria-pressed="baseline" @click="baseline = !baseline">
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
                :aria-pressed="indicator === key"
                @click="indicator = key"
              >
                {{ name }}
              </button>
            </div>
            <small v-else-if="['bias', 'scatter', 'energy'].includes(view)" class="signs"
              ><i />低估 <i />高估</small
            >
            <button class="link" @click="openView('overview')">
              返回总览 <Icon name="back" :size="17" />
            </button>
          </div>
          <div class="chart-context" v-if="!globalView">
            <b>{{ timeLabel(selectedSlot) }}</b>
            <span
              >预测　<strong>{{ format(point?.predicted_kw, '', 2) }} kW</strong></span
            >
            <span v-if="unpaired">仅预测，当前时段无有效实测</span>
            <template v-else>
              <span
                >实测　<strong>{{ format(point?.actual_kw, '', 2) }} kW</strong></span
              >
              <span
                >偏差　<strong
                  >{{ (diff.signed ?? 0) > 0 ? '+' : '' }}{{ format(diff.signed, '', 2) }} kW</strong
                ></span
              >
              <span v-if="partial">有效配对 {{ format(point?.valid_count) }} 格</span>
            </template>
          </div>
          <div class="chart-context" v-else-if="view === 'models'">
            相同样本对比　<b>{{ format(metrics?.benchmarks?.[0]?.valid_count) }} 个网格时段</b>　{{
              indicators[indicator]
            }}
            越低越好
          </div>
          <div class="chart-context" v-else-if="view === 'periods'">
            全日有效配对　<b>{{ format(metrics?.valid_count) }}</b
            >　剔除故障窗口后　<b>{{ format(metrics?.no_gap_count) }}</b>
          </div>
          <div class="chart-context" v-else-if="view === 'districts'">
            当前时段 · 各行政区　<b>平均绝对误差（kW）</b><span>缺测网格不计入排名</span>
          </div>
          <div class="chart-context" v-else>
            预测时段　<b>{{ timeLabel(selectedSlot) }}</b>
            <span>过载 {{ format(target?.overload_count) }} 格</span
            ><span>排队风险 {{ format(target?.queue_count) }} 格</span>
          </div>
          <div v-if="globalView && (summaryError || (spatial && mapError))" class="center-state error">
            {{ summaryError || mapError
            }}<button @click="summaryError ? refresh() : reloadMap()">重试</button>
          </div>
          <div v-else-if="globalView && (!summary || (spatial && !heat))" class="center-state dim">
            {{ summary && spatial && !mapParams ? '目标时段暂无完整预测' : '正在读取图表数据…' }}
          </div>
          <div v-else-if="!globalView && seriesError" class="center-state error">
            {{ seriesError }}<button @click="reloadCurve">重试</button>
          </div>
          <div v-else-if="!globalView && preview && grid" class="center-state dim">
            演示模式仅提供全市数据<button @click="focus()">查看全市</button>
          </div>
          <div v-else-if="!globalView && !curve?.points.length" class="center-state dim">
            {{ curve ? '暂无可用时段' : '正在读取数据…' }}
          </div>
          <ForecastCurve
            v-else-if="view === 'line'"
            :points="curve?.points ?? []"
            :slot="selectedSlot"
            :show-baseline="hasBaseline && baseline"
            @choose="choose"
          />
          <ForecastVisuals
            v-else-if="view === 'bars' || view === 'heat'"
            :key="view"
            :view="view"
            :points="curve?.points ?? []"
            :slot="selectedSlot"
            @choose="choose"
          />
          <ForecastAnalysis
            v-else
            :key="view"
            :view="view"
            :points="curve?.points ?? []"
            :slot="selectedSlot"
            :heat="heat"
            :metrics="metrics"
            :indicator="indicator"
            @choose="choose"
            @district="openDistrict"
          />
          <div class="chart-note"><Icon name="help" :size="18" />{{ views[view].help }}</div>
        </section>
      </div>
    </div>
    <Evaluation ref="evaluation" :summary="summary" :blind="blind" />
    <Breakdown
      ref="breakdown"
      :grid="grid"
      :date="date"
      :points="curve?.points || []"
      :model="curve?.model_name ?? ''"
      :blind="blind"
      :slot="selectedSlot"
      @choose="choose"
    />
    <dialog ref="method">
      <div class="row">
        <h2>历史回测说明</h2>
        <button @click="method?.close()" aria-label="关闭回测说明">
          <Icon name="close" />
        </button>
      </div>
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
      <p>{{ curve?.band_method }}</p>
      <small>{{ summary?.model_name }}　{{ summary?.evaluation_scope }}</small>
    </dialog>
  </main>
</template>

<style scoped>
.mode {
  display: flex;
  padding: 3px;
  border: 1px solid var(--line);
  background: #eef1eb;
  border-radius: 8px;
  font-size: 17px;
}
.mode button[aria-pressed='true'] {
  background: var(--accent);
  color: white;
}
.forecast {
  display: grid;
  grid-template-rows: 62px minmax(0, 1fr);
  gap: 14px;
  padding: 8px 24px 20px;
  background: #f6f6f1;
  min-height: 0;
}
h1 {
  font-size: 26px;
  letter-spacing: 0.5px;
}
header > div,
.key,
.info button,
.search,
.scrub,
.scrub button,
.search button,
.windows b {
  display: flex;
  align-items: center;
}
header > div {
  gap: 17px;
}
header small {
  font-size: 16px;
}
.title span {
  font-size: 16px;
  border-radius: 4px;
  padding: 4px 10px;
  color: #106962;
  background: #dbefea;
}
.info button {
  gap: 8px;
  border: 1px solid var(--line);
  background: var(--panel);
  color: var(--accent);
}
.timeline {
  color: var(--dim);
  font-size: 17px;
}
.timeline b {
  color: var(--accent);
}
.timeline svg {
  color: #91a79d;
}

.workspace {
  display: grid;
  grid-template-columns: 226px minmax(0, 1fr);
  gap: 20px;
  min-height: 0;
}
.chart-menu {
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  padding: 14px 12px 20px;
  overflow: auto;
}
.chart-menu div {
  display: grid;
  gap: 3px;
}
.chart-menu span {
  padding: 6px 14px 7px;
  color: #647c7b;
  font-size: 15px;
  letter-spacing: 1.6px;
}
.chart-menu button {
  display: flex;
  align-items: center;
  gap: 14px;
  text-align: left;
  position: relative;
  min-height: 47px;
  font-size: 18px;
  color: #304e4d;
  padding: 9px 14px;
}
.chart-menu button svg {
  color: #5b8280;
}
.chart-menu button[aria-current] {
  background: #0b7772;
  color: #fff;
  font-weight: 600;
}
.chart-menu button[aria-current] svg {
  color: #fff;
}
.chart-menu button[aria-current] svg:last-child {
  margin-left: auto;
}
.work,
.overview,
.bottom {
  display: grid;
  min-width: 0;
  min-height: 0;
  gap: 16px;
}
.work {
  grid-template-rows: 76px minmax(0, 1fr);
}
.controls {
  padding: 0 26px;
  gap: 22px;
}
.scope,
.time,
.actions,
.link,
.signs,
.chart-context,
.chart-note {
  display: flex;
  align-items: center;
  gap: 10px;
}
.scope {
  position: relative;
  font-size: 18px;
}
.scope > svg {
  color: var(--accent);
}
.scope .search {
  margin-left: 9px;
}
.search-error {
  position: absolute;
  right: 0;
  top: 43px;
  z-index: 4;
  padding: 9px 14px;
  background: #fff5ec;
  border: 1px solid #efd8ba;
  border-radius: 6px;
}
.time {
  padding-left: 25px;
  border-left: 1px solid var(--line);
  gap: 16px;
}
.time b {
  font: 600 27px Arial;
  color: var(--accent);
}
.time small,
.time-note {
  font-size: 17px;
}
.scrub {
  flex: 1;
  gap: 8px;
}
.scrub input {
  flex: 1;
  accent-color: var(--accent);
  height: 23px;
  cursor: pointer;
}
.scrub button {
  color: var(--accent);
  padding: 7px;
}
.scrub button:disabled {
  opacity: 0.35;
}
.link,
.analyze,
.missing-filter {
  background: #edf5f1;
  color: var(--accent);
  font-size: 17px;
  white-space: nowrap;
}
.missing-filter[aria-pressed='true'] {
  background: var(--accent);
  color: white;
}
.overview {
  grid-template-rows: minmax(0, 1.04fr) minmax(0, 0.9fr) minmax(0, 1.38fr);
}
.bottom {
  grid-template-columns: 1fr 1.04fr;
}
.current-values,
.evaluation,
.risk {
  display: grid;
  min-height: 0;
  padding: 22px 30px;
}
.current-values {
  grid-template-rows: 38px minmax(0, 1fr) 44px;
}
.current-values > .center-state {
  grid-row: 2 / 4;
}
h2 {
  font-size: 22px;
}
h2 small,
.evaluation small,
.notes,
.chart-note,
.chart-context {
  font-size: 17px;
  font-weight: 400;
}
h2 small {
  margin-left: 10px;
}
.readings,
.scores {
  display: grid;
  align-items: center;
}
.readings {
  grid-template-columns: 1.25fr 1.25fr 1.2fr 1fr 0.9fr;
}
.readings.unpaired {
  grid-template-columns: 310px 1fr;
}
.only {
  display: flex;
  align-items: center;
  gap: 20px;
  color: var(--dim);
}
.readings .only b {
  color: #a46125;
  font-size: 25px;
  margin: 0;
}
.readings small,
.scores small {
  font-size: 18px;
}
.readings > div + div,
.scores > div + div {
  padding-left: 30px;
  border-left: 1px solid var(--line);
}
.readings b,
.scores b {
  display: block;
  font: 600 39px Arial;
  margin-top: 11px;
  color: #203b3d;
}
.readings > div:first-child b,
.scores > div:first-child b,
.scores > div:nth-child(3) b:not(.error) {
  color: var(--accent);
}
.readings > div:nth-child(2):not(.only) b,
.scores > div:last-child b {
  color: #4d689d;
}
.readings b.positive,
.scores b.error,
.caution {
  color: #ae522c;
}
.notes {
  padding-top: 13px;
  border-top: 1px solid #dfe8e5;
  color: #58706d;
}
.notes b {
  font-weight: 600;
  color: #284745;
  margin-left: 8px;
}
.evaluation {
  grid-template-rows: 38px minmax(0, 1fr);
  gap: 14px;
}
.scores {
  grid-template-columns: repeat(7, 1fr);
}
.scores > div + div {
  padding-left: 22px;
}
.scores b {
  font-size: 31px;
}
.result-chart {
  display: grid;
  grid-template-rows: 46px 57px minmax(0, 1fr) 44px;
  gap: 14px;
  padding: 20px 32px 14px;
  min-height: 0;
}
.chart-context {
  background: #f2f6f2;
  border-radius: 6px;
  padding: 0 19px;
  gap: 24px;
  color: var(--dim);
}
.chart-context strong,
.chart-context b {
  font: 600 21px Arial;
  color: #254947;
}
.chart-context > b:first-child {
  color: var(--accent);
  font-size: 24px;
}
.chart-note {
  color: var(--dim);
  border-top: 1px solid var(--line);
  padding-top: 6px;
}
.signs i {
  height: 13px;
  width: 13px;
  background: #4973a8;
  border-radius: 3px;
  margin-left: 10px;
}
.signs i + i {
  background: #c15b36;
}
.views,
.bar-key,
.bar-key span {
  display: flex;
  align-items: center;
}
.views {
  padding: 3px;
  border-radius: 7px;
  background: #eef2ef;
  border: 1px solid #d9e2db;
  white-space: nowrap;
}
.views button {
  padding: 5px 12px;
  font-size: 16px;
  color: #516865;
}
.views button[aria-pressed='true'] {
  background: white;
  color: var(--accent);
  font-weight: 600;
  box-shadow: 0 1px 4px #0f3a3420;
}
.views.layers {
  position: absolute;
  left: 50%;
  transform: translateX(-50%);
  top: 77px;
  z-index: 2;
  background: #f3f6f2f5;
}
.bar-key {
  gap: 18px;
  color: #425754;
  font-size: 16px;
}
.bar-key span {
  gap: 6px;
  white-space: nowrap;
}
.bar-key span::before {
  content: '';
  width: 12px;
  height: 12px;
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
.result-chart .key {
  gap: 12px;
  font-size: 15px;
  white-space: nowrap;
}
.key {
  gap: 18px;
  color: #385456;
}
.key button {
  padding: 5px 0;
}
.key button[aria-pressed='false'] {
  opacity: 0.6;
  text-decoration: line-through;
}
.key > *::before {
  display: inline-block;
  vertical-align: middle;
  content: '';
  width: 20px;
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
.map {
  min-width: 0;
  display: grid;
  grid-template-rows: 62px minmax(0, 1fr) 89px;
  overflow: hidden;
}
.map > .row {
  padding: 0 18px;
  border-bottom: 1px solid var(--line);
}
.search {
  border: 1px solid var(--line);
  border-radius: 6px;
}
.search input {
  width: 157px;
  background: transparent;
  border: 0;
  font-size: 16px;
  padding: 7px 0 7px 10px;
}
.search button {
  color: var(--accent);
  padding: 7px 10px;
}
.status {
  position: absolute;
  top: 140px;
  right: 18px;
  background: var(--panel);
  border: 1px solid var(--line);
  padding: 6px 14px;
  border-radius: 4px;
}
.map-foot {
  display: grid;
  gap: 4px;
  padding: 10px 20px;
  border-top: 1px solid var(--line);
  align-items: center;
}
.map-foot b {
  font-size: 18px;
}
.risk {
  padding: 18px;
  grid-template-rows: 32px minmax(0, 1fr) 40px;
  gap: 12px;
}
.risk > .row small {
  font-size: 16px;
}
.windows {
  --ink: var(--dim);
  --fill: #edf1ef;
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  border-block: 1px solid var(--line);
}
.windows button {
  text-align: left;
  border-radius: 0;
  padding: 13px 11px;
  display: grid;
  gap: 5px;
  align-items: center;
}
.windows button > small {
  font-size: 15px;
}
.windows button + button {
  border-left: 1px solid var(--line);
}
.windows button[aria-pressed='true'] {
  background: var(--fill);
  box-shadow: inset 0 -3px var(--ink);
}
.windows strong {
  font: 600 28px Arial;
}
.windows b {
  color: var(--ink);
  gap: 7px;
  font-size: 17px;
}
.windows i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ink);
}
.overload {
  --ink: #a53a30;
  --fill: #fdf0ea;
}
.queue {
  --ink: #95500d;
  --fill: #fff6e4;
}
.normal {
  --ink: #08735f;
  --fill: #e8f4ef;
}
.map-foot span {
  color: var(--ink, var(--dim));
  margin-left: 10px;
}
.map-foot button {
  color: var(--accent);
  background: #edf4ef;
}
dialog {
  max-width: 780px;
  max-height: 86%;
  padding: 26px 34px 32px;
  border: 1px solid var(--line);
  border-radius: 10px;
  background: var(--panel);
  color: inherit;
  box-shadow: 0 12px 38px #10292720;
}
dialog::backdrop {
  background: #142d3050;
}
dialog p {
  font-size: 18px;
  line-height: 1.8;
  margin: 14px 0;
}
</style>
