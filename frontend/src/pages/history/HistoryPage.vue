<script setup lang="ts">
import { computed, ref, watch, onUnmounted, onActivated, onDeactivated } from 'vue';
import { request } from '@/api/request';
import { useChatThreadStore } from '@/stores/chatThread';
import { format, timeLabel, type Card, type Detail } from '@/api/models';
import { useDismissible } from '@/composables/useDismissible';
import ShanghaiMap from '@/components/map/ShanghaiMap.vue';
import TrendChart from '@/components/charts/TrendChart.vue';
import Icon from '@/components/layout/Icon.vue';
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue';
import StateView from '@/components/ui/StateView.vue';
import WindowPanel from './WindowPanel.vue';
import ForecastPanel from './ForecastPanel.vue';
import { useHistory } from './useHistory';

const expanded = ref(false);
let keydownBound = false;
function closeMap(e: KeyboardEvent) {
  if (e.key === 'Escape' && expanded.value && !explain.value) expanded.value = false;
}
function bindCloseMap() {
  if (!keydownBound) {
    window.addEventListener('keydown', closeMap);
    keydownBound = true;
  }
}
function unbindCloseMap() {
  if (keydownBound) {
    window.removeEventListener('keydown', closeMap);
    keydownBound = false;
  }
}
bindCloseMap();
onActivated(bindCloseMap);
onDeactivated(() => {
  unbindCloseMap();
  expanded.value = false;
  explain.value = '';
  lookupController?.abort();
});
onUnmounted(() => {
  unbindCloseMap();
  lookupController?.abort();
});

const props = withDefaults(defineProps<{ live?: boolean }>(), { live: false });
const {
  s,
  stream,
  date,
  slot,
  district,
  street,
  grid,
  mode,
  metric,
  playing,
  error,
  retry,
  options,
  heat,
  detail,
  scaleMax,
  setSlot,
  locate,
  clearGrid,
  pickDistrict,
  pickStreet,
  openSupply,
  overview,
  overviewPending,
  source,
  districts,
  districtsPending,
  districtsError,
  streets,
  streetsPending,
  streetsError,
  piles,
  pilesPending,
  supply,
  supplyPending,
  supplyError,
  supplyKind,
  quality,
  heatPending,
  detailPending,
  seriesPending,
  load,
  cars,
} = useHistory(!!props.live);

const kpis = computed(() =>
  Object.fromEntries(
    [...(overview.value?.kpis || []), ...(quality.value?.items || [])].map((k) => [k.key, k]),
  ),
);
const scope = computed(() => street.value || district.value || '全市');
const gridData = computed(() =>
  grid.value ? heat.value?.points.find((g) => g.grid_id === grid.value) : undefined,
);
const pileLabels: Record<string, string> = { ac: '交流', dc: '直流', v2g: 'V2G', unlimited: '不限档' };
const groupColors = ['#0b7c77', '#637fa0', '#8971a4', '#b06932'];
const fields = ['count_share', 'capacity_share'] as const;
const question = '网格 125_120 在 18 点的充电负荷是多少？';
const chat = useChatThreadStore();
const recentAnswer = computed(() => {
  if (chat.loadedDemo !== s.mockEnabled) return null;
  const turns = chat.sessionTurns;
  const last = turns[turns.length - 1];
  if (!last || last.result.archived || !['answered','partial'].includes(last.result.status)) return null;
  const {outputs, primary_result_id, answer} = last.result;
  const primary = outputs.find(item => item.result_id === primary_result_id);
  return {question: last.question, answer: answer || primary?.answer || ''};
});

const explain = ref('');
const explainOpen = computed(() => Boolean(explain.value));
const activeTipRef = ref<HTMLElement>();
const activeHelpRef = ref<HTMLElement>();

function setTipRef(key: string, el: unknown) {
  if (el instanceof HTMLElement) {
    activeTipRef.value = el;
  } else if (explain.value === key) {
    activeTipRef.value = undefined;
  }
}

function toggleExplain(key: string, e: Event) {
  if (explain.value === key) {
    explain.value = '';
  } else {
    activeHelpRef.value = e.currentTarget as HTMLElement;
    explain.value = key;
  }
}

useDismissible({
  open: explainOpen,
  container: activeTipRef,
  ignore: [activeHelpRef],
  restoreFocusTo: activeHelpRef,
  onDismiss: () => {
    explain.value = '';
  },
});

const outage = computed(() => date.value === '2026-09-07');
const frame = computed(() => stream.data?.window);
const mapDate = computed(() => {
  const shown = heat.value?.slot ?? slot.value;
  return (heat.value?.date || date.value) + '　' + (shown ? timeLabel(shown) : props.live ? '等待窗口' : '全天快照');
});
const state = computed(() => stream.stateLabel);
const liveActualKeys = ['charge_load_kw', 'online_pile_count', 'charging_veh_count', 'veh_count', 'alert_count'];
function isKpiPending(key: string) {
  if (props.live && liveActualKeys.includes(key)) {
    return stream.loading && !stream.data;
  }
  return overviewPending.value && !overview.value;
}
function stat(key: string, label: string, icon: string, extra: string, formula = '') {
  const actual =
    props.live && liveActualKeys.includes(key)
      ? stream.data?.metrics[key]
      : undefined;
  const daily = (props.live && liveActualKeys.includes(key) ? undefined : kpis.value[key]) as Card | undefined;
  // Live page mixes realtime KPIs with whole-day offline KPI cards: label the latter explicitly
  // so an early replay window (e.g. 00:15) never looks like it already produced a full day.
  const offline = props.live && !actual && ['energy_kwh', 'load_ratio'].includes(key);
  return {
    key,
    label,
    icon,
    extra: offline ? '离线全天基线 · ' + extra : extra,
    value: actual ? actual.value : daily?.value,
    unit: actual?.unit || daily?.unit || '',
    formula: formula || daily?.formula,
    source: actual ? stream.source : daily?.source_table,
    conversion: daily?.conversion,
  };
}
function number(key: string) {
  const k = kpis.value[key];
  return format(k?.value, k?.unit, 0);
}
const chargingExtra = computed(() => {
  const ratio = stream.data?.metrics.charge_ratio?.value;
  return (ratio == null ? '' : '充电比例 ' + format(ratio, 'ratio') + ' · ') + '有桩网格 · 当前窗口';
});
const cards = computed(() => {
  const common = [
    stat('grid_count', '网格总数', 'grid', '有桩网格 ' + number('grid_with_pile_count')),
    stat('pile_count', '充电桩总数', 'plug', '正常桩 ' + number('normal_pile_count')),
    stat('capacity_kw', '额定容量', 'bolt', '正常桩 ' + number('normal_capacity_kw') + ' kW'),
    stat('energy_kwh', '日充电量', 'forecast', '全天累计 · 96 时段'),
    stat('load_ratio', '日均负载率', 'realtime', '峰值 ' + number('peak_load_ratio')),
    stat(
      'outage_missing_rate_piled',
      '有桩网格缺测率',
      'alert',
      outage.value ? '占全量 ' + number('outage_missing_rate_all') : '当日无指定故障窗口',
    ),
  ];
  if (!props.live) {
    const current = overview.value?.slot_metrics?.charge_load_kw;
    const power = stat(
      slot.value ? 'charge_load_kw' : 'avg_charge_load_kw',
      slot.value ? '时段负荷' : '日均功率',
      'realtime',
      slot.value ? timeLabel(slot.value) : '已观测电量 ÷ 24 h',
      slot.value ? '该时段网侧功率总和' : '日充电量 ÷ 24 h',
    );
    return [
      ...common.slice(0, 4),
      {
        ...power,
        source: source.value,
        value: slot.value
          ? current?.value
          : kpis.value.energy_kwh?.value != null
            ? kpis.value.energy_kwh.value / 24
            : null,
        unit: 'kW',
      },
      ...common.slice(4),
    ];
  }
  return [
    stat(
      'charge_load_kw',
      (grid.value || street.value || district.value || '全市') + '充电负荷',
      'realtime',
      frame.value ? timeLabel(frame.value.slot) + ' – ' + frame.value.end.slice(11, 16) : '等待窗口',
      '各网格窗口平均功率求和',
    ),
    stat('online_pile_count', '在线桩数', 'plug', '按上报桩型估算', '按上报网格及桩型的总桩数末值求和'),
    stat('charging_veh_count', '充电车辆', 'bolt', chargingExtra.value, '当前窗口充电车辆数合计；充电比例 = 充电车辆 ÷ 车流量'),
    stat('veh_count', '车流量', 'car', '有桩网格 · 当前窗口', '当前窗口各车型车辆数去重后求和'),
    common[3],
    common[4],
    stat(
      'alert_count',
      '窗口告警',
      'bell',
      '待处理 ' + (stream.status === 'open' ? format(stream.alerts.total) : '见告警列表'),
      '该窗口命中规则的告警总数',
    ),
  ];
});
function chooseDistrict(name: string) {
  pickDistrict(name === district.value ? '' : name);
}
function setMode(m: 'grid' | 'district') {
  if (m === 'district') clearGrid();
  mode.value = m;
}
function setMetric(key: string) {
  if (options.value.some((o) => o.key === key)) metric.value = key;
}
const query = ref(''),
  lookupError = ref('');
let lookupId = 0;
let lookupController: AbortController | null = null;
watch([date, slot, query], () => {
  lookupId++;
  lookupController?.abort();
  lookupController = null;
  lookupError.value = '';
});
async function findGrid() {
  const id = query.value.trim(),
    ticket = ++lookupId;
  lookupError.value = '';
  if (!/^\d+_\d+$/.test(id)) {
    lookupError.value = '请输入网格编号，例如 125_120';
    return;
  }
  playing.value = false;
  const hit = heat.value?.points.find((p) => p.grid_id === id);
  if (hit) {
    locate(hit);
    return;
  }
  lookupController?.abort();
  const controller = new AbortController();
  lookupController = controller;
  try {
    const { data } = await request<Detail>(
      '/history/grid/' + encodeURIComponent(id),
      { date: date.value, slot: 0 },
      'GET',
      undefined,
      { signal: controller.signal },
    );
    if (ticket !== lookupId || controller.signal.aborted) return;
    const pileCount = data.metrics.find((v) => v.key === 'pile_count')?.value;
    if (pileCount === 0) openSupply({ ...data.grid, pile_count: 0 });
    else locate(data.grid);
  } catch (e) {
    if (ticket === lookupId && !controller.signal.aborted) {
      lookupError.value = (e as Error).message;
    }
  }
}
const slide = ref<number | null>(null);
const shownSlot = computed(() => slide.value ?? slot.value);
const sliderValue = computed(() => (slide.value == null && props.live ? Math.max(1, slot.value) : shownSlot.value));
const sliderText = computed(() => {
  if (props.live && slide.value == null && !frame.value) return '等待窗口';
  return timeLabel(shownSlot.value) + '　' + shownSlot.value + '/96';
});
function commit() {
  if (slide.value != null) {
    setSlot(slide.value);
    slide.value = null;
  }
}
</script>
<template>
  <main id="main-content" tabindex="-1" class="history" :class="{ realtime: live }">
    <StateView
      v-if="error || (live && stream.error)"
      class="failure-banner"
      state="error"
      compact
      :message="error || stream.error"
      @retry="retry"
    />
    <section class="kpis quick" aria-label="核心指标">
      <article
        v-for="c in cards"
        :key="c.key"
        class="panel stat"
        :class="{ warn: c.icon === 'alert' || c.icon === 'bell', active: metric === c.key }"
      >
        <button
          type="button"
          class="kpi-main"
          :disabled="!options.some((o) => o.key === c.key)"
          @click="setMetric(c.key)"
        >
          <span class="kpi-label"><Icon :name="c.icon" :size="18" />{{ c.label }}</span>
          <SkeletonBlock
            v-if="c.value == null && isKpiPending(c.key)"
            class="kpi-skeleton"
            variant="line"
            :lines="1"
          />
          <span v-else class="number"
            >{{ format(c.value, c.unit, c.key === 'charge_load_kw' ? 1 : 0) }}
            <small>{{ c.unit === 'ratio' ? '' : c.unit }}</small></span
          >
          <small>{{ c.extra }}</small>
        </button>
        <button
          type="button"
          class="help"
          :aria-label="'查看' + c.label + '口径'"
          :aria-expanded="explain === c.key"
          @click.stop="toggleExplain(c.key, $event)"
        >
          ?
        </button>
        <Transition name="apple-pop">
          <div
            v-if="explain === c.key"
            :ref="(el) => setTipRef(c.key, el)"
            class="tip"
            role="note"
          >
            {{ c.formula }} {{ c.conversion }}<br />{{ c.source }}
          </div>
        </Transition>
      </article>
    </section>
    <div class="middle">
      <aside class="left">
        <section class="panel box ranking">
          <div class="panel-title">
            <h2>行政区日充电量</h2>
            <small>{{ live ? '离线全天 · ' : '' }}kWh</small>
          </div>
          <SkeletonBlock
            v-if="districtsPending && !districts?.items.length"
            variant="line"
            :lines="8"
          />
          <StateView
            v-else-if="districtsError && !districts?.items.length"
            state="error"
            compact
            :message="districtsError"
            @retry="retry"
          />
          <StateView
            v-else-if="!districts?.items.length"
            state="empty"
            compact
            message="暂无行政区排行数据"
          />
          <template v-else>
            <button
              v-for="(d, i) in districts.items"
              :key="d.name"
              type="button"
              class="rank"
              :class="{ active: district === d.name }"
              @click="chooseDistrict(d.name)"
            >
              <i>{{ String(i + 1).padStart(2, '0') }}</i><span>{{ d.name }}</span>
              <span class="track"
                ><b :style="{ width: (100 * (d.value || 0)) / (districts.items[0].value || 1) + '%' }"
              /></span>
              <strong>{{ format(d.value, '', 0) }}</strong>
            </button>
          </template>
        </section>
        <section class="panel box structure">
          <div class="panel-title">
            <h2>桩型结构</h2>
            <small>{{ live ? '离线全天 · ' : '' }}全市占比</small>
          </div>
          <SkeletonBlock
            v-if="pilesPending && !piles?.groups.length"
            variant="line"
            :lines="2"
          />
          <StateView
            v-else-if="!piles?.groups.length"
            state="empty"
            compact
            message="暂无桩型结构数据"
          />
          <template v-else>
            <div class="row legend">
              <span v-for="(group, i) in piles.groups" :key="group.group_key"
                ><i :style="{ color: groupColors[i] }" /> {{ pileLabels[group.group_key] }}</span
              >
            </div>
            <div class="row" v-for="field in fields" :key="field">
              <small>{{ field === 'count_share' ? '数量' : '容量' }}</small>
              <div class="stack">
                <span
                  v-for="(group, i) in piles.groups"
                  :key="group.group_key"
                  :style="{ width: group[field] * 100 + '%', background: groupColors[i] }"
                  :title="pileLabels[group.group_key] + ' ' + format(group[field], 'ratio')"
                  >{{ group[field] > 0.13 ? (100 * group[field]).toFixed(1) + '%' : '' }}</span
                >
              </div>
            </div>
          </template>
        </section>
        <RouterLink class="panel ask" :to="recentAnswer ? '/chat' : { path: '/chat', query: { q: question } }">
          <Icon name="chat" :size="27" />
          <div class="ask-copy">
            <b>智能问数</b>
            <small v-if="recentAnswer" :title="recentAnswer.answer">{{ recentAnswer.question }} · {{ recentAnswer.answer }}</small>
            <small v-else>{{ question }}</small>
          </div>
          <Icon name="forward" :size="21" />
        </RouterLink>
      </aside>
      <section class="panel geo" :class="{ expanded }">
        <div class="map-head panel-title">
          <div class="map-title">
            <h2>{{ live ? '实时充电分布' : '充电空间分布' }}</h2>
            <small>{{ format(heat?.points.length) }} {{ mode === 'grid' ? '个网格' : '个行政区' }}</small>
          </div>
          <button type="button" class="scope" @click="pickDistrict('')">{{ scope }}{{ district ? ' ×' : '' }}</button>
          <form class="grid-search" @submit.prevent="findGrid">
            <input
              v-model="query"
              type="search"
              aria-label="网格编号"
              maxlength="12"
              placeholder="查网格 125_120"
            />
            <button type="submit" title="定位网格" aria-label="定位网格"><Icon name="search" :size="17" /></button>
            <div class="lookup" role="alert" v-if="lookupError">{{ lookupError }}</div>
          </form>
          <div class="segment" role="group" aria-label="空间粒度">
            <button type="button" :class="{ active: mode === 'grid' }" @click="setMode('grid')">网格</button
            ><button type="button" :class="{ active: mode === 'district' }" @click="setMode('district')">区划</button>
          </div>
          <select :aria-label="live ? '实时地图指标' : '地图指标'" v-model="metric">
            <option v-for="item in options" :key="item.key" :value="item.key">{{ item.label }}</option>
          </select>
          <button
            type="button"
            class="expand-map"
            :aria-label="expanded ? '收起地图' : '展开地图'"
            :aria-expanded="expanded"
            :title="expanded ? '收起地图 (Esc)' : '展开地图'"
            @click="expanded = !expanded"
          >
            <Icon :name="expanded ? 'shrink' : 'expand'" :size="18" />
          </button>
        </div>
        <div class="frame" :class="{ stale: live && stream.stale }">
          <ShanghaiMap
            :heat="heat"
            :selected="gridData || detail?.grid"
            :district="district"
            :street="street"
            :scale-max="scaleMax"
            @district="chooseDistrict"
            @grid="locate"
          />
          <div class="map-info">
            <i />{{ !live && s.dateRange ? s.dateRange.join(' 至 ') + ' · 区间地图' : mapDate }} · {{ live ? state : source }}{{ heatPending ? ' · 更新中' : '' }}
          </div>
          <section class="detail location" v-if="grid">
            <div class="row">
              <b>网格 {{ grid }}</b
              ><button type="button" aria-label="清除定位" @click="clearGrid"><Icon name="close" :size="17" /></button>
            </div>
            <p>
              {{ gridData?.district || detail?.grid.district }} ·
              {{ gridData?.street || detail?.grid.street }}
            </p>
            <div class="row highlight" v-if="gridData">
              <span>{{ options.find((o) => o.key === metric)?.label }}</span>
              <b
                >{{
                  gridData.value == null
                    ? gridData.quality === 'undefined'
                      ? '无定义'
                      : '缺测'
                    : format(gridData.value, gridData.unit)
                }}
                {{ gridData.unit === 'ratio' ? '' : gridData.unit }}</b
              >
            </div>
            <small v-if="!live && s.dateRange">{{ date }} 当日明细</small>
            <div v-for="v in detail?.metrics" :key="v.key" class="row">
              <span>{{ v.label }}</span><b
                >{{ format(v.value, v.unit) }} {{ v.unit === 'ratio' ? '' : v.unit }}</b
              >
            </div>
            <SkeletonBlock v-if="detailPending && !detail" variant="line" :lines="4" />
            <small v-else-if="!detail">{{ error ? '当前数据不可用' : '暂无网格明细' }}</small>
            <RouterLink
              v-if="live"
              :to="{ path: '/history', query: { date, slot, focus: district, street, grid, metric } }"
              >历史详情 ↗</RouterLink
            >
          </section>
        </div>
      </section>
      <aside class="right">
        <section class="panel box ranking streets">
          <div class="panel-title">
            <h2>街道日充电量 TOP 10</h2>
            <small>{{ live ? '离线 · ' : '' }}{{ district || '全市' }} · kWh</small>
          </div>
          <SkeletonBlock
            v-if="streetsPending && !streets?.items.length"
            variant="line"
            :lines="6"
          />
          <StateView
            v-else-if="streetsError && !streets?.items.length"
            state="error"
            compact
            :message="streetsError"
            @retry="retry"
          />
          <StateView
            v-else-if="!streets?.items.length"
            state="empty"
            compact
            :message="(district || '全市') + '暂无街道排行数据'"
          />
          <template v-else>
            <button
              type="button"
              class="rank"
              v-for="(d, i) in streets.items"
              :key="d.name"
              :class="{ active: street === d.name }"
              @click="pickStreet(street === d.name ? '' : d.name, d.district)"
            >
              <i>{{ String(i + 1).padStart(2, '0') }}</i><span>{{ d.name }}</span>
              <span class="track"
                ><b :style="{ width: (100 * (d.value || 0)) / (streets.items[0].value || 1) + '%' }"
              /></span>
              <strong>{{ format(d.value, '', 0) }}</strong>
            </button>
          </template>
        </section>
        <section class="panel box match">
          <div class="panel-title">
            <h2>供需匹配 <small>TOP 50{{ live ? ' · 离线全天' : '' }}</small></h2>
            <div class="segment" role="group" aria-label="供需类型">
              <button type="button" :class="{ active: supplyKind === 'gap' }" @click="supplyKind = 'gap'">缺口</button
              ><button type="button" :class="{ active: supplyKind === 'idle' }" @click="supplyKind = 'idle'">闲置</button>
            </div>
            <button
              type="button"
              class="area-help"
              aria-label="查看供需匹配口径"
              title="查看供需匹配口径"
              :aria-expanded="explain === 'supply'"
              @click.stop="toggleExplain('supply', $event)"
            >
              ?
            </button>
          </div>
          <Transition name="apple-pop">
            <div
              v-if="explain === 'supply'"
              :ref="(el) => setTipRef('supply', el)"
              class="tip"
              role="note"
            >
              {{ supply?.formula }}<br />{{ supply?.scope_note }}
            </div>
          </Transition>
          <div class="supply-row">
            <small>网格编号</small><small>行政区</small><small>桩数</small><small>得分</small>
          </div>
          <div class="candidates" :key="supplyKind">
            <SkeletonBlock
              v-if="supplyPending && !supply?.items.length"
              variant="line"
              :lines="5"
            />
            <StateView
              v-else-if="supplyError && !supply?.items.length"
              state="error"
              compact
              :message="supplyError"
              @retry="retry"
            />
            <StateView
              v-else-if="!supply?.items.length"
              state="empty"
              compact
              :message="supplyKind === 'gap' ? '当前暂无缺口候选网格' : '当前暂无闲置候选网格'"
            />
            <template v-else>
              <button
                v-for="item in supply.items"
                :key="item.grid_id"
                type="button"
                class="supply-row"
                :title="item.street + ' · 点击定位'"
                @click="openSupply(item)"
              >
                <b>{{ item.grid_id }}</b><span>{{ item.district }}</span
                ><span>{{ item.pile_count }}</span
                ><strong>{{ format(item.score, '', 2) }}</strong>
              </button>
            </template>
          </div>
        </section>
        <section class="panel box quality">
          <div class="panel-title">
            <h2>数据质量与口径</h2>
            <small :class="{ warn: outage }"
              >{{ live ? '离线 · ' : '' }}{{ outage ? '17:00–20:00 故障' : '全天监测' }}</small
            >
            <button
              type="button"
              class="area-help"
              aria-label="查看数据质量口径"
              title="查看数据质量口径"
              :aria-expanded="explain === 'quality'"
              @click.stop="toggleExplain('quality', $event)"
            >
              ?
            </button>
          </div>
          <div class="row">
            <span>故障窗口全量缺测率</span><b>{{ number('outage_missing_rate_all_observed') }}</b>
          </div>
          <Transition name="apple-pop">
            <div
              v-if="explain === 'quality'"
              :ref="(el) => setTipRef('quality', el)"
              class="tip"
              role="note"
            >
              缺测不补零 · 容量含全部状态的桩
            </div>
          </Transition>
        </section>
      </aside>
    </div>
    <div class="timeline panel">
      <button type="button" @click="playing = !playing" :aria-label="playing ? '暂停' : '播放'">
        {{ playing ? 'Ⅱ' : '▶' }}
      </button>
      <button type="button" v-if="!live" :class="{ active: !slot }" @click="setSlot(0)">全天</button>
      <time>{{ date }}</time>
      <button v-if="!live && s.dateRange" type="button" @click="setSlot(0)">退出区间地图</button>
      <input
        type="range"
        @pointerdown="playing = false"
        :min="live ? 1 : 0"
        max="96"
        :value="sliderValue"
        aria-label="时段"
        @input="slide = +($event.target as HTMLInputElement).value"
        @change="commit"
      />
      <strong>{{ sliderText }}</strong>
      <button
        type="button"
        v-if="live"
        class="latest"
        @click="
          playing = false;
          stream.go();
        "
        :disabled="!stream.slot && !playing"
      >
        回到最新
      </button>
      <button
        type="button"
        class="reset"
        @click="
          pickDistrict('');
          playing = false;
          live ? stream.go() : setSlot(0);
        "
      >
        重置
      </button>
    </div>
    <footer class="bottom">
      <section class="panel day-curve">
        <div class="panel-title">
          <h2>
            日内曲线 <small>{{ scope }}{{ live ? ' · 离线全天基线' : '' }}</small>
          </h2>
          <div class="legend">
            <i style="color: var(--accent)" /> 负荷　<i style="color: var(--blue)" /> 车流　<span
              class="warn"
              v-if="outage"
              >故障窗口</span
            >
          </div>
        </div>
        <SkeletonBlock
          v-if="seriesPending && !load.length && !cars.length"
          variant="chart"
          height="140px"
        />
        <TrendChart v-else :load="load" :cars="cars" :slot="slot" :outage="outage" @select="setSlot" />
      </section>
      <WindowPanel :live="live" :stream="stream" :mock="s.mockEnabled" />
      <ForecastPanel :slot="slot" :date="date" />
    </footer>
  </main>
</template>
<style scoped src="./history.css"></style>
