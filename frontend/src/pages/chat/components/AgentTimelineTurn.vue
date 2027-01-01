<script setup lang="ts">
import { computed, ref } from 'vue';
import {
  displayOutputs,
  isVisualResult,
  isVisualTurn,
  projectOutput,
  selectedOutput,
  type TurnNode,
} from '@/stores/chatThread';
import Icon from '@/components/layout/Icon.vue';
import { humanizeClockText } from '../charting/clockFormat';
import { engineNames, hbaseKey, provenanceBadge, queryMethodInfo, sourceDetail, uniqueReads } from '../evidence';
import { MARK_LABELS, resolveDefaultMark } from '../charting/compat';
import { normalizeSpec } from '../charting/spec';
import InlineCompactTable from './InlineCompactTable.vue';
import MiniChartThumb from './MiniChartThumb.vue';
import StageProgress from './StageProgress.vue';
import AnswerBody from './AnswerBody.vue';

const readStatus: Record<string, string> = { ok: '成功', empty: '空结果', failed: '失败', unavailable: '不可用' };

const props = withDefaults(
  defineProps<{
    turn: TurnNode;
    isActive?: boolean;
    isLatest?: boolean;
    disabled?: boolean;
  }>(),
  {
    isActive: false,
    isLatest: false,
    disabled: false,
  },
);

const emit = defineEmits<{
  (e: 'pick', turnId: string, output: string): void;
  (e: 'select', turnId: string): void;
  (e: 'toggleFavorite', turnId: string): void;
}>();

const manualExpanded = ref(false);
const progress = computed(() => props.turn.result.progress);
const reads = computed(() => uniqueReads(props.turn.result.read_log ?? []).map(read => {
  const linked = props.turn.result.outputs.flatMap(output => {
    const step = output.trace?.find(t => t.status !== 'skipped' && t.read_id === read.read_id);
    return step ? [{ title: output.title, key: hbaseKey(step) }] : [];
  });
  return { ...read, key: linked[0]?.key, results: linked.map(item => item.title).join('、') };
}));
const runtimeNote = computed(() => progress.value.find(p => p.actor === 'runtime' && p.status === 'ok')?.title);
const thoughtSteps = computed(() => progress.value.filter(p => (p.kind || 'stage') === 'thought'));
const thoughtCount = computed(() => thoughtSteps.value.length);
const routeCount = computed(() => progress.value.filter(p => (p.kind || 'stage') === 'route').length);
const thoughtPreview = computed(() => {
  const first = thoughtSteps.value.find(p => (p.thought || p.detail || '').trim());
  const text = String(first?.thought || first?.detail || '').replace(/\s+/g, ' ').trim();
  return text.length > 96 ? text.slice(0, 95) + '…' : text;
});
const chosenEnginesText = computed(() => {
  const names: string[] = [];
  const labelMap: Record<string, string> = { mysql: 'MySQL', hive: 'Hive', hbase: 'HBase' };
  for (const item of progress.value) {
    for (const route of item.routes || []) {
      const chosen = route.chosen ? labelMap[route.chosen] || route.chosen : '';
      if (chosen && !names.includes(chosen)) names.push(chosen);
    }
  }
  return names.join(' / ');
});
const visibleOutputs = computed(() => displayOutputs(props.turn));
const selected = computed(() => projectOutput(props.turn));
const selectedVisual = computed(() => isVisualResult(selected.value.result));
const visual = computed(() => isVisualTurn(props.turn));
const modelSummary = computed(() => {
  const u = props.turn.result.usage;
  if (!u) return '';
  const tokens = u.tokens_reported ? ' · ' + u.tokens + ' tokens' : '';
  const count = reads.value.length || u.reads;
  return '模型请求 ' + u.calls + ' 次 · 工具调用 ' + u.tool_calls + ' 次 · 数据读取 ' + count + ' 次' + tokens;
});
const normalized = computed(() => normalizeSpec(selected.value.result));
const activeOutputId = computed(() => selected.value.result.result_id ?? '');

const methodInfo = computed(() => queryMethodInfo(selected.value.result.query_method));

const cardTitle = computed(() => {
  const title = normalized.value.spec.title?.trim();
  if (title) return humanizeClockText(title);
  const outputTitle = selectedOutput(props.turn)?.title?.trim();
  if (outputTitle) return humanizeClockText(outputTitle);
  return humanizeClockText(props.turn.question);
});

const visualChartLabel = computed(() => {
  const mark = resolveDefaultMark(normalized.value.table, normalized.value.spec, selected.value.view?.mark);
  return MARK_LABELS[mark] || '图表预览';
});

function durationText(ms: number) {
  return ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(1)} 秒`;
}
const formattedTotalMs = computed(() => {
  const ms = props.turn.result.elapsed_ms;
  return ms == null ? '' : durationText(Number(ms));
});
const formattedReadMs = computed(() => {
  const total = reads.value.reduce((sum, read) => sum + (Number(read.duration_ms ?? 0) || 0), 0);
  return total > 0 ? durationText(total) : '';
});
const reconNotice = computed(() => {
  const result = selected.value.result;
  const report = result.reconciliation ?? props.turn.result.reconciliation ?? null;
  const requested = Boolean(
    result.reconciliation_requested
    || props.turn.result.reconciliation_requested
    || /对\s*[账帐撞]|交叉验证|核验两库/.test(props.turn.question || ''),
  );
  if (report) {
    const status = String(report.status || '');
    const message = String(report.message || '').trim();
    if (status === 'incomplete' || report.comparable === false) {
      return { tone: 'warn', status, text: `双库对账未完成${message ? `：${message}` : ''} 当前结果不能视为 MySQL 与 Hive 已核对一致。` };
    }
    if (status === 'different') {
      return { tone: 'warn', status, text: `双库对账发现差异${message ? `：${message}` : ''}` };
    }
    if (status === 'observed_only') {
      return { tone: 'warn', status, text: `双库对账仅有观察值，无法判定一致${message ? `：${message}` : ''}` };
    }
    return { tone: 'ok', status, text: `双库对账完成${message ? `：${message}` : ''}` };
  }
  if (requested) {
    return { tone: 'warn', status: 'missing', text: '未返回双库对账结果：以下只是普通查询结果，不能视为 MySQL 与 Hive 已核对一致。' };
  }
  return null;
});
const rowCount = computed(() => normalized.value.table.row_count || normalized.value.table.rows.length);
const labels = {boundary: '范围说明', partial: '部分完成', failed: '查询失败', cancelled: '已停止',
  clarify: '口径确认', answered: ''};
const stateLabel = computed(() => props.turn.result.archived ? '历史归档' : labels[props.turn.result.status]);
const capsuleSource = computed(() => selected.value.result.sources?.map(s => s.name).join('、'));
const fullAnswer = computed(() => {
  const raw = humanizeClockText(props.turn.result.answer || selected.value.result.answer || '').trim();
  const unmet = props.turn.result.unmet ?? [];
  if (!raw || !unmet.length) return raw;
  const unmetSet = new Set(unmet.map((item) => humanizeClockText(item).trim()).filter(Boolean));
  const kept: string[] = [];
  for (const line of raw.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) {
      if (kept.length && kept[kept.length - 1] !== '') kept.push('');
      continue;
    }
    if (!unmetSet.has(trimmed)) kept.push(trimmed);
  }
  while (kept.length && kept[kept.length - 1] === '') kept.pop();
  return kept.join('\n');
});

function toggleSteps() {
  manualExpanded.value = !manualExpanded.value;
}

function onSelectTurn() {
  if (props.disabled) return;
  emit('select', props.turn.id);
}

function onToggleFavorite() {
  emit('toggleFavorite', props.turn.id);
}
</script>

<template>
  <article
    class="timeline-turn"
    :class="{ active: isActive, latest: isLatest, visual }"
    :data-turn-id="turn.id"
  >
    <div class="prompt-row">
      <div class="prompt-bubble" :title="turn.time ? `提问时间 ${turn.time}` : undefined">
        <p class="prompt-text">{{ turn.question }}</p>
      </div>
    </div>

    <div v-if="!turn.result.archived && (progress.length || modelSummary || reads.length)" class="steps-row">
      <button
        v-if="!manualExpanded"
        type="button"
        class="steps-collapsed-pill"
        :aria-expanded="false"
        :aria-label="`展开思维链与执行记录，共 ${progress.length} 步`"
        @click="toggleSteps"
      >
        <span class="capsule-main">
          <span class="capsule-spark" aria-hidden="true">✦</span>
          <span class="capsule-title">思维链</span>
          <span class="pill-sep" aria-hidden="true">·</span>
          <span class="pill-count">{{ progress.length }} 步</span>
          <template v-if="thoughtCount">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span class="pill-thought-badge">AI 思考 {{ thoughtCount }}</span>
          </template>
          <template v-if="routeCount">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span class="pill-route-badge">选源评分 {{ routeCount }}</span>
          </template>
          <template v-if="chosenEnginesText">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span class="capsule-source pill-table" :title="chosenEnginesText">{{ chosenEnginesText }}</span>
          </template>
          <template v-else-if="runtimeNote">
            <span class="capsule-source pill-table" :title="runtimeNote"> · {{ runtimeNote }}</span>
          </template>
          <template v-else-if="capsuleSource">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span
              class="capsule-source pill-table"
              :title="capsuleSource"
            >
              {{ capsuleSource }}
            </span>
          </template>
          <template v-if="formattedReadMs || formattedTotalMs">
            <span class="pill-sep" aria-hidden="true">·</span>
            <span v-if="formattedReadMs && formattedTotalMs" class="pill-ms">
              数据读取 {{ formattedReadMs }} · 整轮 {{ formattedTotalMs }}
            </span>
            <span v-else-if="formattedReadMs" class="pill-ms">数据读取 {{ formattedReadMs }}</span>
            <span v-else class="pill-ms">整轮 {{ formattedTotalMs }}</span>
          </template>
        </span>
        <span class="capsule-toggle">
          <span>展开</span>
          <span class="pill-caret" aria-hidden="true">▾</span>
        </span>
      </button>

      <p
        v-if="!manualExpanded && thoughtPreview"
        class="collapsed-thought-preview"
        data-testid="collapsed-thought-preview"
        title="点击上方胶囊展开完整思维链"
        @click="toggleSteps"
      >
        <span class="preview-dot" aria-hidden="true" />
        <span class="preview-label">{{ thoughtSteps[0]?.thought_source === 'rule' ? '规则解析' : '思考预览' }}：</span>
        <span>{{ thoughtPreview }}</span>
      </p>

      <div v-if="manualExpanded" class="steps-expanded">
        <div class="steps-expanded-bar">
          <span class="steps-bar-label">
            <span class="capsule-spark" aria-hidden="true">✦</span>
            <span>思维链与执行记录 · {{ progress.length }} 步</span>
          </span>
          <button
            type="button"
            class="steps-collapse-btn"
            :aria-expanded="true"
            @click="toggleSteps"
          >
            <span v-if="formattedReadMs || formattedTotalMs" class="pill-ms">
              <template v-if="formattedReadMs">数据读取 {{ formattedReadMs }}</template>
              <template v-if="formattedReadMs && formattedTotalMs"> · </template>
              <template v-if="formattedTotalMs">整轮 {{ formattedTotalMs }}</template>
            </span>
            <span>收起</span>
            <span class="pill-caret" aria-hidden="true">▴</span>
          </button>
        </div>

        <p v-if="modelSummary" class="model-summary">{{ modelSummary }}</p>
        <StageProgress :progress="progress" :stages="turn.result.usage?.stages" />
        <details v-if="reads.length" class="read-log">
          <summary class="read-log-summary">
            <span>本轮实际读取 {{ reads.length }} 次</span>
            <svg class="read-chevron" width="12" height="12" viewBox="0 0 12 12" fill="none" aria-hidden="true">
              <path d="M3 4.5L6 7.5L9 4.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" />
            </svg>
          </summary>
          <div class="read-log-list">
            <div v-for="read in reads" :key="read.read_id" class="read-log-item">
              <div class="read-line-main">
                <b>{{ read.read_id }} · {{ engineNames[read.engine] ?? read.engine }}</b>
                <span>{{ readStatus[read.status] ?? read.status }}<template v-if="read.row_count != null"> · {{ read.row_count }} 行</template><template v-if="read.cache_hits"> · 复用 {{ read.cache_hits }} 次</template><template v-if="read.duration_ms != null"> · {{ durationText(Number(read.duration_ms)) }}</template><template v-if="read.connect_ms"> · 冷连接 {{ durationText(Number(read.connect_ms)) }}</template><template v-if="read.connect_ms && read.read_ms != null"> · 热读取 {{ durationText(Number(read.read_ms)) }}</template></span>
              </div>
              <p class="read-source">{{ read.source }}</p>
              <p v-if="read.key" class="read-meta">{{ read.key }}</p>
              <p v-if="read.results" class="read-meta">关联结果 · {{ read.results }}</p>
              <details v-if="read.sql" class="read-sql-fold"><summary>查看 SQL</summary><pre>{{ read.sql }}</pre></details>
            </div>
          </div>
        </details>
      </div>
    </div>

    <div class="output-row">
      <div v-if="stateLabel || turn.result.unmet.length" class="turn-status" :data-status="turn.result.status">
        <strong v-if="stateLabel">{{ stateLabel }}</strong>
        <p v-for="(reason,i) in turn.result.unmet" :key="i">{{ reason }}</p>
      </div>
      <p v-if="turn.interrupted" role="status" class="interrupted-note">
        仅保留已核验的分项，服务器保存状态未确认。
      </p>
      <!-- Visual / Data Result Card -->
      <div
        v-if="visual"
        role="button"
        tabindex="0"
        class="result-card"
        :class="{ selected: isActive, disabled }"
        :aria-pressed="isActive"
        @click="onSelectTurn"
        @keydown.enter.prevent="onSelectTurn"
        @keydown.space.prevent="onSelectTurn"
      >
        <div class="card-head">
          <span class="card-title" :title="cardTitle">{{ cardTitle }}</span>
          <span
            class="trust-badge"
            :class="`tone-${methodInfo.tone}`"
            :title="methodInfo.description"
            data-testid="query-method-badge"
          >
            <span class="trust-dot" aria-hidden="true" />
            <span>{{ [provenanceBadge(selected.result) || '来源未知', methodInfo.label].join(' · ') }}</span>
          </span>
          <button
            type="button"
            :disabled="turn.result.archived"
            class="fav-btn"
            :class="{ saved: turn.favorite }"
            :aria-label="turn.favorite ? '取消收藏' : '收藏'"
            :aria-pressed="turn.favorite"
            :title="turn.favorite ? '取消收藏' : '收藏此分析'"
            @click.stop="onToggleFavorite"
            @keydown.stop
          >
            <Icon name="star" :size="13" />
          </button>
        </div>

        <p v-if="sourceDetail(selected.result)" class="source-detail">{{ sourceDetail(selected.result) }}</p>
        <AnswerBody v-if="fullAnswer" class="card-answer" data-testid="turn-full-answer" :text="fullAnswer" />
        <p
          v-if="reconNotice"
          class="recon-banner"
          :class="reconNotice.tone"
          :data-reconciliation-status="reconNotice.status"
          data-testid="turn-reconciliation-notice"
          role="status"
        >
          <strong>{{ reconNotice.tone === 'ok' ? '双库对账' : '对账提示' }}</strong>
          <span>{{ reconNotice.text }}</span>
        </p>

        <InlineCompactTable
          :outputs="visibleOutputs"
          :selected-output-id="activeOutputId"
          :table="normalized.table"
          :spec="normalized.spec"
          :disabled="disabled"
          @select-output="(outputId) => emit('pick', turn.id, outputId)"
        />

        <div v-if="selectedVisual" class="card-visual-bar">
          <MiniChartThumb
            :table="normalized.table"
            :spec="normalized.spec"
            :view="selected.view"
            :kind="selected.result.chart_type"
            :width="72"
            :height="40"
          />
          <div class="visual-meta">
            <span class="visual-kind">{{ visualChartLabel }}</span>
            <span v-if="rowCount > 0" class="visual-rows">{{ rowCount }} 行数据</span>
          </div>
          <span class="visual-cta" :class="{ active: isActive }">
            {{ isActive ? '查看图表与证据' : '展开图表' }}
          </span>
        </div>
      </div>

      <!-- Non-Visual: Direct Reply / Concept / Boundary / Clarify Card -->
      <div
        v-else-if="fullAnswer || !turn.result.unmet.length"
        role="button"
        tabindex="0"
        class="direct-bubble"
        :class="{ selected: isActive, boundary: turn.result.status === 'boundary', disabled }"
        :aria-pressed="isActive"
        @click="onSelectTurn"
        @keydown.enter.prevent="onSelectTurn"
        @keydown.space.prevent="onSelectTurn"
      >
        <div class="direct-head">
          <span class="direct-speaker">
            <Icon name="chat" :size="13" />
            <span>沪电助手</span>
          </span>
        </div>
        <AnswerBody class="direct-answer" :text="fullAnswer" />
      </div>
    </div>
  </article>
</template>

<style scoped>
.timeline-turn {
  display: grid;
  gap: 8px;
  padding: 2px 0 14px;
  font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'PingFang SC', 'Microsoft YaHei', sans-serif);
  font-variant-numeric: tabular-nums;
}

.interrupted-note {
  margin: 0 0 8px;
  font-size: 13px;
  color: var(--ink-sub);
}

.model-summary {
  margin: -2px 0 2px;
  color: var(--ink-muted, #617575);
  font-size: 11px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.prompt-row,
.steps-row,
.output-row {
  min-width: 0;
}

/* Stage 1: Right-aligned Apple conversational question bubble */
.prompt-row {
  display: flex;
  justify-content: flex-end;
}

.prompt-bubble {
  max-width: 88%;
  padding: 8px 13px;
  border-radius: 16px 16px 4px 16px;
  background: #eae9e2;
  color: var(--ink, #192f32);
  transition: background-color 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.timeline-turn.active .prompt-bubble {
  background: var(--teal, #087c78);
  color: #fffefa;
  box-shadow: 0 2px 10px rgba(8, 124, 120, 0.18);
}

.prompt-text {
  margin: 0;
  font-size: 13px;
  line-height: 1.48;
  font-weight: 500;
  color: inherit;
  overflow-wrap: anywhere;
}

/* Stage 2A: Default collapsed 1-line Apple capsule */
.steps-collapsed-pill {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 32px;
  padding: 5px 12px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  color: var(--ink-muted, #617575);
  font-size: 11.5px;
  line-height: 1.3;
  text-align: left;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(25, 47, 50, 0.03);
  transition: border-color 0.15s ease, background-color 0.15s ease, box-shadow 0.15s ease;
}

.steps-collapsed-pill:hover {
  border-color: rgba(8, 124, 120, 0.32);
  background: #f8fbf9;
  box-shadow: 0 2px 6px rgba(8, 124, 120, 0.07);
}

.steps-collapsed-pill:hover .capsule-toggle {
  color: var(--teal, #087c78);
}

.steps-collapsed-pill:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.capsule-main {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 5px;
  overflow: hidden;
  white-space: nowrap;
}

.capsule-spark {
  color: var(--teal, #087c78);
  font-size: 11px;
  line-height: 1;
  flex-shrink: 0;
}

.capsule-title {
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
  flex-shrink: 0;
}

.pill-sep {
  color: rgba(25, 47, 50, 0.24);
  flex-shrink: 0;
}

.pill-count {
  color: var(--ink-sub, #3d5250);
  font-weight: 500;
  flex-shrink: 0;
}

.pill-thought-badge {
  color: #3f54a3;
  font-weight: 600;
  flex-shrink: 0;
}

.pill-route-badge {
  color: #256b8e;
  font-weight: 600;
  flex-shrink: 0;
}

.collapsed-thought-preview {
  display: flex;
  align-items: baseline;
  gap: 4px;
  margin: 1px 6px 0;
  padding: 4px 9px;
  border-radius: 8px;
  background: rgba(77, 99, 184, 0.05);
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--ink-sub, #3d5250);
  cursor: pointer;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.collapsed-thought-preview .preview-dot {
  flex-shrink: 0;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: #4d63b8;
  align-self: center;
}

.collapsed-thought-preview .preview-label {
  flex-shrink: 0;
  color: #3f54a3;
  font-weight: 600;
}

.collapsed-thought-preview span:last-child {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.capsule-source {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--ink-muted, #617575);
}

.pill-table {
  color: #42597a;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  font-weight: 600;
}

.pill-ms {
  color: var(--ink-muted, #617575);
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 11px;
  flex-shrink: 0;
}

.capsule-toggle {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--ink-muted, #617575);
  transition: color 0.15s ease;
}

.pill-caret {
  font-size: 10px;
  line-height: 1;
}

/* Stage 2B: Expanded Apple-polished step cards */
.steps-expanded {
  display: grid;
  gap: 8px;
  padding-top: 2px;
  animation: steps-expand-in 160ms cubic-bezier(0.22, 1, 0.36, 1) both;
}

@keyframes steps-expand-in {
  from {
    opacity: 0;
    transform: translateY(-4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.steps-expanded-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 2px 3px 0;
}

.steps-bar-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-sub, #3d5250);
}

.steps-collapse-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 8px;
  min-height: 22px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-muted, #617575);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.steps-collapse-btn:hover {
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  color: var(--teal, #087c78);
}

.steps-collapse-btn:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.turn-status {
  color:#8b4918; background:#fff7e8; padding:9px 12px; line-height:1.6; font-size:13px;
  border-radius:10px; margin-bottom:6px; overflow-wrap:anywhere;
}
.turn-status p { margin:2px 0 0; }
.turn-status[data-status="answered"] { color:var(--ink-sub); background:var(--card-bg); }
.result-card {
  display: grid;
  gap: 10px;
  padding: 12px 13px;
  border-radius: var(--radius-subcard, 14px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
  cursor: pointer;
  transition: border-color 0.16s ease, box-shadow 0.16s ease, background-color 0.16s ease;
}

.result-card:hover:not(.disabled):not(.selected) {
  border-color: rgba(8, 124, 120, 0.34);
  box-shadow: 0 2px 6px rgba(25, 47, 50, 0.05), 0 8px 22px rgba(25, 47, 50, 0.05);
}

.result-card:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.result-card.selected {
  border: 2px solid var(--teal, #087c78);
  padding: 11px 12px;
  background: var(--card-bg, #fffefa);
  box-shadow:
    0 0 0 3px var(--teal-ring, rgba(8, 124, 120, 0.16)),
    0 4px 14px rgba(8, 124, 120, 0.08);
}

.result-card.disabled {
  cursor: default;
  opacity: 0.85;
}

.card-head {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.card-answer {
  margin: 0;
  font-size: 13.5px;
  line-height: 1.65;
  color: var(--ink, #173d46);
  overflow-wrap: anywhere;
}
.recon-banner {
  display: flex;
  gap: 6px;
  align-items: baseline;
  margin: 0;
  padding: 7px 10px;
  border-radius: 9px;
  font-size: 12px;
  line-height: 1.55;
  overflow-wrap: anywhere;
}
.recon-banner strong { flex: 0 0 auto; font-weight: 700; }
.recon-banner.warn {
  color: #8b4918;
  background: #fff7e8;
  border: 1px solid rgba(190, 120, 30, 0.22);
}
.recon-banner.ok {
  color: #075e5a;
  background: rgba(8, 124, 120, 0.08);
  border: 1px solid rgba(8, 124, 120, 0.16);
}

.card-visual-bar {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 8px;
  border-radius: 10px;
  border: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  background: var(--surface-subtle, #edf4f4);
  min-width: 0;
}

.visual-meta {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  flex: 1;
}

.visual-kind {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #173d46);
}

.visual-rows {
  font-size: 11px;
  color: var(--ink-muted, #586e75);
}

.visual-cta {
  flex-shrink: 0;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--ink-sub, #385961);
  white-space: nowrap;
}

.visual-cta.active {
  color: var(--teal, #007873);
}

.card-title {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink, #192f32);
  letter-spacing: -0.01em;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trust-badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
  font-size: 10.5px;
  font-weight: 500;
  padding: 1.5px 7px;
  border-radius: var(--radius-pill, 999px);
  line-height: 1.35;
}

.trust-dot {
  width: 5.5px;
  height: 5.5px;
  border-radius: 50%;
  flex-shrink: 0;
}

.trust-badge.tone-teal {
  color: #076c68;
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.trust-badge.tone-teal .trust-dot {
  background: var(--apple-green, #34c759);
}

.trust-badge.tone-amber {
  color: var(--amber, #b26a1e);
  background: var(--amber-soft, rgba(178, 106, 30, 0.10));
}

.trust-badge.tone-amber .trust-dot {
  background: #e5851a;
}

.trust-badge.tone-blue {
  color: #2f5f93;
  background: rgba(47, 95, 147, 0.10);
}

.trust-badge.tone-blue .trust-dot {
  background: #3d7ab8;
}

.trust-badge.tone-neutral {
  color: var(--ink-sub, #526561);
  background: rgba(25, 47, 50, 0.07);
}

.trust-badge.tone-neutral .trust-dot {
  background: #82938f;
}

.fav-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ink-muted, #617575);
  opacity: 0.65;
  flex-shrink: 0;
  cursor: pointer;
  transition: opacity 0.15s ease, background-color 0.15s ease, color 0.15s ease;
}

.result-card:hover .fav-btn,
.result-card.selected .fav-btn,
.fav-btn.saved,
.fav-btn:focus-visible {
  opacity: 1;
}

.fav-btn:hover {
  background: var(--surface-subtle, #f0efe9);
  color: var(--amber, #b26a1e);
}

.fav-btn:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 1px;
}

.fav-btn.saved {
  color: #d4891c;
}

.fav-btn.saved :deep(svg) {
  fill: #f4c65d;
}

/* Stage 3B: Direct Reply / Concept / Boundary Card */
.direct-bubble {
  display: grid;
  gap: 6px;
  padding: 10px 13px;
  border-radius: var(--radius-subcard, 14px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #fffefa);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
  cursor: pointer;
  transition: border-color 0.16s ease, box-shadow 0.16s ease, background-color 0.16s ease;
}

.direct-bubble:hover:not(.disabled):not(.selected) {
  border-color: rgba(8, 124, 120, 0.32);
}

.direct-bubble:focus-visible {
  outline: 2px solid var(--teal, #087c78);
  outline-offset: 2px;
}

.direct-bubble.selected {
  border: 2px solid var(--teal, #087c78);
  padding: 9px 12px;
  box-shadow: 0 0 0 3px var(--teal-ring, rgba(8, 124, 120, 0.16));
}

.direct-bubble.boundary {
  border-color: rgba(178, 106, 30, 0.25);
  background: #fffbf2;
}

.direct-bubble.disabled {
  cursor: default;
  opacity: 0.85;
}

.direct-head {
  display: flex;
  align-items: center;
  gap: 6px;
}

.direct-speaker {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  font-weight: 600;
  color: var(--teal, #087c78);
}

.direct-badge {
  font-size: 10.5px;
  padding: 1.5px 7px;
  border-radius: var(--radius-pill, 999px);
  font-weight: 500;
  line-height: 1.35;
}

.direct-badge.tone-teal {
  color: #076c68;
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.direct-badge.tone-amber {
  color: var(--amber, #b26a1e);
  background: var(--amber-soft, rgba(178, 106, 30, 0.10));
}

.direct-badge.tone-slate {
  color: #42597a;
  background: var(--slate-soft, rgba(91, 107, 130, 0.10));
}

.direct-answer {
  margin: 0;
  font-size: 13px;
  line-height: 1.58;
  color: var(--ink, #192f32);
  overflow-wrap: anywhere;
}

@media (prefers-reduced-motion: reduce) {
  .steps-expanded {
    animation: none;
  }
  .prompt-bubble,
  .steps-collapsed-pill,
  .capsule-toggle,
  .steps-collapse-btn,
  .result-card,
  .fav-btn,
  .direct-bubble {
    transition: none;
  }
}
.source-detail { font-size: 12px; color: var(--ink-sub); overflow-wrap: anywhere; margin: 0; }
.read-log {
  margin-top: 4px;
  padding: 8px 12px;
  border-radius: 12px;
  border: 1px solid rgba(25, 47, 50, 0.08);
  background: rgba(255, 254, 250, 0.85);
  font-size: 11.5px;
  line-height: 1.6;
  overflow-wrap: anywhere;
}
.read-log-summary {
  list-style: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  color: var(--ink-sub, #3d5250);
  font-weight: 600;
  user-select: none;
}
.read-log-summary::-webkit-details-marker,
.read-sql-fold summary::-webkit-details-marker { display: none; }
.read-chevron { transition: transform 0.15s ease; color: var(--ink-muted, #617575); }
.read-log[open] > .read-log-summary .read-chevron { transform: rotate(180deg); }
.read-log-list { margin-top: 8px; display: grid; gap: 7px; }
.read-log-item {
  padding: 8px 10px;
  border-radius: 9px;
  background: rgba(248, 250, 249, 0.9);
  border: 1px solid rgba(25, 47, 50, 0.06);
}
.read-line-main { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 4px 10px; color: var(--ink, #192f32); }
.read-source, .read-meta { margin: 2px 0 0; color: var(--ink-muted, #617575); font-size: 11px; }
.read-sql-fold { margin-top: 4px; }
.read-sql-fold summary { list-style: none; cursor: pointer; color: var(--teal, #087c78); font-size: 11px; }
.read-log pre {
  white-space: pre-wrap;
  word-break: break-word;
  margin: 5px 0 0;
  padding: 7px 9px;
  border-radius: 7px;
  background: #eef2f0;
  font-size: 11px;
  max-height: 220px;
  overflow: auto;
}
</style>
