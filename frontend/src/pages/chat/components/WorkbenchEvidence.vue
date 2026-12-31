<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import type { ChartSpec, MapSpec, ResultViewData, ResultTable } from '@/api/models';
import Icon from '@/components/layout/Icon.vue';
import type { MapSelection } from '@/stores/dashboard';
import QuestionMap from '@/components/map/QuestionMap.vue';
import type { ChartViewConfig } from '../charting/transform';
import { rankPartition } from '../charting/spec';
import DataTable from './DataTable.vue';
import EvidencePanel from './EvidencePanel.vue';

export type EvidenceTab = 'table' | 'evidence' | 'map';

const props = withDefaults(
  defineProps<{
    activeTab: EvidenceTab;
    visualTurn: { id: string; result: ResultViewData } | null;
    hasPendingVisual: boolean;
    table: ResultTable;
    rawDetailSpec: ChartSpec;
    rawDetailView?: ChartViewConfig;
    effectiveDate: string;
    mapSpec?: MapSpec | null;
    mapFocusSummary: string;
    hasMapOverride: boolean;
    evidenceFooterText: string;
    archived?: boolean;
    resolvedFavorite: boolean;
    mockEnabled?: boolean;
  }>(),
  {
    mapSpec: null,
    mockEnabled: false,
  },
);

const emit = defineEmits<{
  (e: 'update:activeTab', tab: EvidenceTab): void;
  (e: 'toggleFavorite'): void;
  (e: 'jumpDashboard'): void;
  (e: 'regionChange', region: MapSelection): void;
}>();

const TAB_ORDER = computed<EvidenceTab[]>(() =>
  props.mapSpec ? ['map', 'table', 'evidence'] : ['table', 'evidence'],
);
const shownTab = computed<EvidenceTab>(() =>
  props.activeTab === 'map' && !props.mapSpec ? 'table' : props.activeTab,
);
const partition = computed(() => rankPartition(props.visualTurn?.result));
const needsRow = computed(() => Boolean(partition.value && !props.mapSpec));
const panel = ref<HTMLElement>();
watch(() => props.mapFocusSummary, () => {
  if (partition.value && shownTab.value === 'map') panel.value?.scrollIntoView?.({ block: 'nearest' });
}, { flush: 'post' });
const tabRefs = ref<Partial<Record<EvidenceTab, HTMLButtonElement | null>>>({});

watch(
  () => props.mapSpec,
  (spec) => {
    if (!spec && props.activeTab === 'map') {
      emit('update:activeTab', 'table');
    }
  },
);

function setTabRef(tab: EvidenceTab, el: unknown) {
  tabRefs.value[tab] = el instanceof HTMLButtonElement ? el : null;
}

function selectTab(tab: EvidenceTab) {
  emit('update:activeTab', tab);
}

function onTabKeydown(tab: EvidenceTab, e: KeyboardEvent) {
  const order = TAB_ORDER.value;
  const current = order.indexOf(tab);
  let nextIndex = -1;
  if (e.key === 'ArrowRight') nextIndex = (current + 1) % order.length;
  else if (e.key === 'ArrowLeft') nextIndex = (current - 1 + order.length) % order.length;
  else if (e.key === 'Home') nextIndex = 0;
  else if (e.key === 'End') nextIndex = order.length - 1;
  if (nextIndex < 0 || current < 0) return;

  e.preventDefault();
  const nextTab = order[nextIndex];
  selectTab(nextTab);
  tabRefs.value[nextTab]?.focus();
}
</script>

<template>
  <section ref="panel" class="evidence-tabs-panel apple-card" aria-label="数据明细与证据区">
    <div class="evidence-head">
      <div class="apple-segmented evidence-segmented" role="tablist" aria-label="分析证据切换">
        <button
          v-if="mapSpec"
          :ref="(el) => setTabRef('map', el)"
          type="button"
          role="tab"
          class="seg-btn tab-btn"
          :class="{ active: shownTab === 'map' }"
          :aria-selected="shownTab === 'map'"
          :tabindex="shownTab === 'map' ? 0 : -1"
          @click="selectTab('map')"
          @keydown="onTabKeydown('map', $event)"
        >
          <span>地理分布</span>
          <span v-if="hasMapOverride" class="tab-dot" title="已联动图表选点" aria-hidden="true" />
        </button>

        <button
          :ref="(el) => setTabRef('table', el)"
          type="button"
          role="tab"
          class="seg-btn tab-btn"
          :class="{ active: shownTab === 'table' }"
          :aria-selected="shownTab === 'table'"
          :tabindex="shownTab === 'table' ? 0 : -1"
          @click="selectTab('table')"
          @keydown="onTabKeydown('table', $event)"
        >
          <span>数据明细</span>
          <small v-if="table.rows.length" class="tab-count">
            {{ table.row_count || table.rows.length }}
          </small>
        </button>

        <button
          :ref="(el) => setTabRef('evidence', el)"
          type="button"
          role="tab"
          class="seg-btn tab-btn"
          :class="{ active: shownTab === 'evidence' }"
          :aria-selected="shownTab === 'evidence'"
          :tabindex="shownTab === 'evidence' ? 0 : -1"
          @click="selectTab('evidence')"
          @keydown="onTabKeydown('evidence', $event)"
        >
          <span>SQL 与口径</span>
        </button>
      </div>

      <div class="evidence-actions">
        <button
          type="button"
          class="fav-btn"
          :class="{ saved: resolvedFavorite }"
          :disabled="archived || !visualTurn || hasPendingVisual || visualTurn.id === 'stream'"
          :aria-pressed="resolvedFavorite"
          @click="emit('toggleFavorite')"
        >
          <Icon name="star" :size="14" />
          <span>{{ resolvedFavorite ? '已收藏' : '收藏' }}</span>
        </button>

        <button
          type="button"
          class="jump-btn"
          :disabled="!visualTurn?.result.link || hasPendingVisual || needsRow"
          :title="needsRow ? '请选择带定位图标的街道或网格' : '携带当前区/街道/网格/时段跳转监控大屏'"
          @click="emit('jumpDashboard')"
        >
          <span>定位到大屏 →</span>
        </button>
      </div>
    </div>

    <div class="tab-body" role="tabpanel">
      <div v-if="shownTab === 'map' && mapSpec" class="lazy-map-shell tab-panel-enter">
        <div v-if="mapFocusSummary" class="map-override-bar">
          <Icon name="pin" :size="13" />
          <span>当前定位 · {{ mapFocusSummary }}</span>
        </div>
        <div class="map-frame">
          <QuestionMap
            :map-spec="mapSpec"
            :batch-id="visualTurn?.result.facts?.forecast_context?.batch_id"
            :run-id="visualTurn?.result.facts?.data_freshness?.run_id"
            @region-change="emit('regionChange', $event)"
          />
        </div>
      </div>

      <div v-else-if="shownTab === 'table'" class="tab-panel-enter">
        <DataTable
          :table="table" :spec="rawDetailSpec" :view="rawDetailView" :max-height="290"
          :result="visualTurn?.result" :pending="hasPendingVisual" :selection="mapSpec"
          @locate="emit('regionChange', $event)"
        />
        <div v-if="evidenceFooterText || table.truncated" class="evidence-foot">
          <span v-if="evidenceFooterText" class="source-meta">{{ evidenceFooterText }}</span>
          <span v-if="table.truncated" class="truncated-pill">
            结果已截断，当前展示前 {{ table.rows.length }} 行
          </span>
        </div>
      </div>

      <div v-else-if="shownTab === 'evidence'" class="tab-panel-enter">
        <EvidencePanel
          v-if="visualTurn"
          :result="visualTurn.result"
          :mock-enabled="mockEnabled"
        />
        <p v-else class="tab-waiting-note">
          当前没有可展示的查询依据。
        </p>
      </div>
    </div>
  </section>
</template>

<style scoped>
.apple-card {
  background: var(--card-bg, #fffefa);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: var(--radius-card, 18px);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
}

.evidence-tabs-panel {
  flex-shrink: 0;
  min-width: 0;
  overflow: hidden;
}

.evidence-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 12px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}

.apple-segmented {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: var(--radius-control, 10px);
  background: var(--surface-segment, rgba(25, 47, 50, 0.065));
}

.seg-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  padding: 4px 11px;
  min-height: 28px;
  border: none;
  border-radius: 8px;
  background: transparent;
  color: var(--ink-sub, #3d5250);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, color 140ms ease, box-shadow 140ms ease;
}

.seg-btn:not(:disabled):hover {
  color: var(--ink, #192f32);
}

.seg-btn.active,
.seg-btn.active:not(:disabled):hover {
  background: var(--card-bg, #fffefa);
  color: var(--ink, #192f32);
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(25, 47, 50, 0.1), 0 0.5px 1px rgba(25, 47, 50, 0.06);
}

.tab-count {
  font-size: 11px;
  font-weight: 600;
  padding: 0 6px;
  border-radius: var(--radius-pill, 999px);
  background: rgba(25, 47, 50, 0.07);
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
}

.tab-btn.active .tab-count {
  background: var(--teal-soft, rgba(8, 124, 120, 0.1));
  color: var(--teal, #087c78);
}

.tab-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--amber, #b26a1e);
}

.evidence-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.fav-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 12px;
  min-height: 32px;
  border-radius: var(--radius-control, 10px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  color: var(--ink-sub, #3d5250);
  font-size: 12.5px;
  font-weight: 500;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}

.fav-btn:not(:disabled):hover {
  border-color: var(--rule-strong, rgba(25, 47, 50, 0.14));
  background: var(--rail-bg, #f7f6f1);
  color: var(--ink, #192f32);
}

.fav-btn.saved,
.fav-btn.saved:not(:disabled):hover {
  border-color: rgba(217, 119, 6, 0.34);
  background: #fff9ec;
  color: var(--amber, #b26a1e);
}

.fav-btn.saved :deep(svg) {
  fill: #f5b841;
  stroke: #b26a1e;
}

.fav-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.jump-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 15px;
  min-height: 32px;
  border-radius: var(--radius-pill, 999px);
  background: var(--teal, #087c78);
  border: 1px solid var(--teal, #087c78);
  color: #fffefa;
  font-size: 12.5px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.jump-btn:not(:disabled):hover {
  background: var(--teal-hover, #066360);
  border-color: var(--teal-hover, #066360);
}

.jump-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.tab-body {
  padding: 12px 16px 14px;
}

.tab-panel-enter {
  animation: wb-tab-fade 150ms cubic-bezier(0.22, 1, 0.36, 1) both;
}

@keyframes wb-tab-fade {
  from {
    opacity: 0;
    transform: translateY(3px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.evidence-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}

.source-meta {
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
}

.truncated-pill {
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
  color: var(--amber, #b26a1e);
  font-size: 11px;
  font-weight: 500;
}

.tab-waiting-note {
  padding: 18px 4px;
  font-size: 13px;
  color: var(--ink-muted, #617575);
}

.lazy-map-shell {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.map-override-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 7px 11px;
  border-radius: 10px;
  background: var(--slate-soft, rgba(91, 107, 130, 0.08));
  color: var(--slate, #5b6b82);
  font-size: 12px;
  font-weight: 500;
}

.map-frame {
  min-height: 380px;
  height: clamp(400px, 48vh, 500px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: 12px;
  overflow: hidden;
  background: var(--card-bg, #fffefa);
}

@media (max-width: 720px) {
  .evidence-head {
    padding: 10px 12px;
  }
  .tab-body {
    padding: 10px 12px 12px;
  }
}

@media (max-width: 560px) {
  .evidence-segmented {
    width: 100%;
  }
  .evidence-segmented .seg-btn {
    flex: 1 1 0;
    padding: 4px 6px;
    font-size: 12px;
  }
  .evidence-actions {
    width: 100%;
    justify-content: flex-end;
  }
}

@media (prefers-reduced-motion: reduce) {
  .tab-panel-enter {
    animation: none;
  }
  .seg-btn,
  .fav-btn,
  .jump-btn {
    transition: none;
  }
}
</style>
