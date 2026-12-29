<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import type { ChatTurnData, StageStep } from '@/api/models';
import { isUncertifiedResult } from '../charting/highlights';
import StageProgress from './StageProgress.vue';
import { engineNames, fields, readDescription, sourceModes, windowLabel } from '../evidence';

type StepWithMeta = StageStep & {
  title?: string;
  tags?: string[];
};

const props = withDefaults(
  defineProps<{
    result: ChatTurnData;
    mockEnabled?: boolean;
    embedded?: boolean;
  }>(),
  {
    mockEnabled: false,
    embedded: false,
  },
);

const copyLabel = ref('复制 SQL');
const copied = ref(false);
let resetTimer: number | undefined;

const CHECK_LABELS: Record<string, string> = {
  scope_window_coverage: '对象与窗口核对',
  recomputed: '独立复算',
  no_nan_or_inf: '空值与异常浮点清洗',
  slot_range_valid: '时段区间校验 (1..96)',
  non_empty_or_honest: '结果完整性核验',
  facts_match_rows: '结论数值复核',
  boundary_enforced: '边界安全保护',
};

// Only copy server-rendered SQL. Never substitute user-supplied values in the browser.
function hasBindings(sql: string) {
  const unquoted = sql.replace(/'(?:''|\\.|[^'\\])*'|"(?:""|\\.|[^"\\])*"/g, '');
  return /:\w*[A-Za-z_]\w*|\?|%(?:\(\w+\))?s\b/.test(unquoted);
}
const sqlReads = computed(() => {
  const reads = (props.result.trace ?? []).filter(t => t.sql);
  const sql = props.result.sql;
  if (!sql || reads.length > 1) return reads;
  if (!reads.length) return [{sql, tool: 'SQL', params: undefined, engine: null, task_id: null}];
  return hasBindings(reads[0].sql!) && !hasBindings(sql) ? [{...reads[0], sql}] : reads;
});
const sqlText = computed(() => sqlReads.value.map(t => t.sql?.trim().replace(/;$/, '')).join(';\n\n'));
const copyable = computed(() => !!sqlText.value && !hasBindings(sqlText.value));
const lookups = computed(() => (props.result.trace ?? []).filter(t => !t.sql));

const steps = computed<StepWithMeta[]>(() => (props.result.steps || []) as StepWithMeta[]);
const traceList = computed(() => props.result.trace || []);
const planList = computed(() => props.result.plan || []);
const semantic = computed(() => props.result.semantic);
const checks = computed(() => props.result.checks || []);

const guardStep = computed<StepWithMeta | undefined>(() =>
  steps.value.find((s) => s.stage === 'guard'),
);

const isUncertified = computed(() => isUncertifiedResult(props.result));

const guardStatusInfo = computed(() => {
  const g = guardStep.value;
  if (g) {
    if (g.status === 'failed') {
      return { tone: 'failed', label: g.title || '6 关 AST 安全护栏', state: '已拦截', detail: g.detail, tags: g.tags || [], ms: g.elapsed_ms };
    }
    if (g.status === 'skipped') {
      return { tone: 'muted', label: g.title || '6 关 AST 安全护栏', state: '无需校验', detail: g.detail, tags: g.tags || [], ms: g.elapsed_ms };
    }
    if (g.status === 'ok') return { tone: 'ok', label: g.title || '6 关 AST 安全护栏', state: '已通过', detail: g.detail, tags: g.tags || [], ms: g.elapsed_ms };
  }
  return null;
});

const summaryCountText = computed(() => {
  if (steps.value.length) return `${steps.value.length} 步`;
  if (traceList.value.length) return `${traceList.value.length} 步`;
  if (sqlText.value || planList.value.length || semantic.value) return '展开详情';
  return props.mockEnabled ? '本地查询' : '无查询语句';
});

const filterEntries = computed(() => fields(semantic.value?.filters ?? {}));

const filterText = computed(() =>
  filterEntries.value.map((e) => `${e.key}=${e.value}`).join('；'),
);

function checkLabel(name: string): string {
  return CHECK_LABELS[name] || name;
}

async function copySql() {
  if (!copyable.value) return;
  try {
    await navigator.clipboard.writeText(sqlText.value);
    copyLabel.value = '已复制';
    copied.value = true;
  } catch {
    copyLabel.value = '请选中语句手动复制';
    copied.value = false;
  }
  window.clearTimeout(resetTimer);
  resetTimer = window.setTimeout(() => {
    copyLabel.value = '复制 SQL';
    copied.value = false;
  }, 2400);
}

watch(
  () => props.result,
  () => {
    copyLabel.value = '复制 SQL';
    copied.value = false;
  },
);

onUnmounted(() => {
  window.clearTimeout(resetTimer);
});
</script>

<template>
  <div v-if="embedded" class="evidence-embedded" aria-label="SQL 与口径证据">
    <div class="audit-banner" :class="isUncertified ? 'amber' : 'teal'">
      <div class="banner-main">
        <span class="banner-pill">
          <span class="pill-dot" aria-hidden="true" />
          {{ isUncertified ? 'AI 生成 SQL' : result.semantic?.certified ? '认证语义口径' : '查询依据' }}
        </span>
        <span class="banner-desc">
          {{
            isUncertified
              ? '模型生成 SQL，口径未经认证，请结合下方语句与明细复核'
              : '请结合数据范围和核验记录复核本项结果'
          }}
        </span>
      </div>
      <div v-if="guardStatusInfo" class="guard-pill" :class="'tone-' + guardStatusInfo.tone">
        <span>{{ guardStatusInfo.label }}</span>
        <b>{{ guardStatusInfo.state }}</b>
        <code v-if="guardStatusInfo.ms != null">{{ Math.round(guardStatusInfo.ms) }} ms</code>
      </div>
    </div>

    <section class="ev-card">
      <div class="ev-card-head">
        <h4>{{ sqlText ? '查询 SQL' : '读取范围' }}</h4>
        <button
          v-if="copyable"
          type="button"
          class="copy"
          :class="{ copied }"
          @click="copySql"
        >
          {{ copied ? '✓ 已复制' : copyLabel }}
        </button>
      </div>
      <p v-if="sqlText && !copyable" class="muted-note">此记录仅提供参数化 SQL，请参照绑定参数核对。</p>
      <div v-for="(read, i) in sqlReads" :key="i" class="ev-read">
        <b>{{ read.task_id || i + 1 }} · {{ engineNames[read.engine ?? ''] ?? (read.tool === 'hive_query' ? 'SQL 查询' : read.tool) }}</b>
        <pre class="sql-code">{{ read.sql }}</pre>
        <details v-if="read.params && Object.keys(read.params).length">
          <summary>绑定参数</summary>
          <pre class="sql-code">{{ JSON.stringify(read.params, null, 2) }}</pre>
        </details>
      </div>
      <p v-for="(read, i) in lookups" :key="'read' + i" class="ev-read">
        <b>{{ read.task_id ?? read.tool }} · {{ read.source }}</b>
        {{ readDescription(read) }}
      </p>
      <p v-if="!sqlText && !lookups.length" class="muted-note">
        {{ mockEnabled ? '当前使用本地演示数据，未执行数据库 SQL。' : '本次回答未生成 SQL 语句。' }}
      </p>
    </section>

    <div class="ev-grid">
      <section class="ev-card">
        <div class="ev-card-head">
          <h4>指标与数据范围</h4>
        </div>
        <div v-if="semantic" class="semantic-body">
          <ul v-if="semantic.metrics?.length" class="metric-list">
            <li v-for="m in semantic.metrics" :key="m.key">
              <span class="metric-name">
                <b>{{ m.label }}</b>
                <small v-if="m.unit">({{ m.unit === 'ratio' ? '%' : m.unit }})</small>
              </span>
              <code v-if="m.formula" class="formula-code">{{ m.formula }}</code>
            </li>
          </ul>
          <div v-if="semantic.tables?.length || semantic.grain || semantic.playbook" class="meta-chips">
            <span v-for="tbl in semantic.tables || []" :key="tbl" class="chip chip-table">
              ⊞ {{ tbl }}
            </span>
            <span v-if="semantic.grain" class="chip chip-neutral">粒度: {{ semantic.grain }}</span>
            <span v-if="semantic.playbook" class="chip chip-playbook">剧本: {{ semantic.playbook }}</span>
          </div>
          <div v-if="filterEntries.length" class="filter-row">
            <span class="filter-label">筛选条件</span>
            <span v-for="item in filterEntries" :key="item.key" class="chip chip-filter">
              {{ item.key }} {{ item.value }}
            </span>
          </div>
        </div>
        <p v-else class="muted-note">
          {{ mockEnabled ? '本地演示口径与指标定义页一致。' : '本次回答未返回额外语义口径信息。' }}
        </p>
      </section>

      <section class="ev-card">
        <div class="ev-card-head">
          <h4>护栏与结果核验</h4>
        </div>
        <div v-if="guardStatusInfo" class="guard-detail-box" :class="'tone-' + guardStatusInfo.tone">
          <div class="guard-detail-head">
            <b>{{ guardStatusInfo.label }}</b>
            <span class="guard-state">{{ guardStatusInfo.state }}</span>
          </div>
          <p v-if="guardStatusInfo.detail" class="guard-detail-text">{{ guardStatusInfo.detail }}</p>
          <div v-if="guardStatusInfo.tags.length" class="meta-chips">
            <span v-for="t in guardStatusInfo.tags" :key="t" class="chip chip-neutral">{{ t }}</span>
          </div>
        </div>
        <ul v-if="checks.length" class="check-list">
          <li v-for="(c, idx) in checks" :key="idx" :class="{ failed: !c.passed }">
            <span class="check-badge">{{ c.passed ? '通过' : '告警' }}</span>
            <b>{{ checkLabel(c.name) }}</b>
            <small v-if="c.detail">{{ c.detail }}</small>
          </li>
        </ul>
        <p v-else-if="!guardStatusInfo" class="muted-note">暂无额外核验记录。</p>
      </section>
    </div>

    <section v-for="e in result.outputs?.[0]?.evidence" :key="e.evidence_id" class="ev-card scope-evidence">
      <div class="ev-card-head">
        <h4>{{ e.actual_source }} · {{ sourceModes[e.mode] ?? e.mode }}</h4>
        <span>任务 {{ e.task_id }} · 请求 {{ engineNames[e.engine ?? e.expected_source] ?? e.expected_source }} {{ e.unit }}</span>
      </div>
      <p>{{ windowLabel(e) }}</p>
      <dl>
        <div v-for="item in fields(e.coverage)" :key="item.key">
          <dt>{{ item.key }}</dt><dd>{{ item.value }}</dd>
        </div>
      </dl>
      <p v-if="e.error" class="uncertified-warn">{{ e.error }}</p>
    </section>
    <details class="ev-card">
      <summary>执行日志 · {{ summaryCountText }}</summary>
      <StageProgress v-if="steps.length" :steps="steps" :live="false" />
      <p v-for="step in planList" :key="step.step" class="plan-line">
        {{ step.task_id ?? step.step }}. [{{ step.role }} / {{ step.tool }}] {{ step.summary }}
        <small v-if="step.depends_on?.length">依赖 {{ step.depends_on.join('、') }}</small>
      </p>
      <div v-if="traceList.length" class="trace-list">
        <div v-for="(t, i) in traceList" :key="i" class="trace-line">
          <b class="trace-tool">{{ t.tool }}</b>
          <span class="trace-summary">{{ t.summary }}</span>
          <code v-if="t.params && Object.keys(t.params).length">{{ t.params }}</code>
          <span class="trace-meta">
            <span v-if="t.source" class="trace-source">⊞ {{ t.source }}</span>
            <code v-if="t.row_count != null">{{ t.row_count }} 行</code>
            <code v-if="t.elapsed_ms != null">{{ Math.round(t.elapsed_ms) }} ms</code>
          </span>
        </div>
      </div>
      <p v-if="!steps.length && !planList.length && !traceList.length" class="muted-note">
        {{ mockEnabled ? '查询使用本地演示数据。' : '本次回答未返回取数链路记录。' }}
      </p>
    </details>
  </div>

  <details v-else class="execution">
    <summary>
      证据审计与 SQL
      <span>{{ summaryCountText }}</span>
    </summary>

    <div class="evidence-sections">
      <section class="ev-section">
        <h4>口径说明</h4>
        <p v-if="isUncertified" class="uncertified-warn" role="note">
          模型生成 SQL，口径未经认证
        </p>
        <div v-if="semantic" class="semantic-body">
          <ul v-if="semantic.metrics?.length" class="metric-list">
            <li v-for="m in semantic.metrics" :key="m.key">
              <b>{{ m.label }}</b>
              <span v-if="m.unit"> ({{ m.unit }})</span>
              <code v-if="m.formula">{{ m.formula }}</code>
            </li>
          </ul>
          <p v-if="semantic.grain || semantic.tables?.length" class="semantic-meta">
            <span v-if="semantic.grain">粒度：{{ semantic.grain }}</span>
            <span v-if="semantic.tables?.length">数据表：{{ semantic.tables.join(', ') }}</span>
            <span v-if="semantic.playbook">剧本：{{ semantic.playbook }}</span>
          </p>
          <p v-if="filterText" class="semantic-meta">筛选条件：{{ filterText }}</p>
        </div>
        <p v-else class="muted-note">
          {{ mockEnabled ? '本地演示口径与指标定义页一致。' : '本次回答未返回额外语义口径信息。' }}
        </p>

        <ul v-if="checks.length" class="check-list">
          <li v-for="(c, idx) in checks" :key="idx" :class="{ failed: !c.passed }">
            <span class="check-badge">{{ c.passed ? '通过' : '告警' }}</span>
            <b>{{ c.name }}</b>
            <small v-if="c.detail">{{ c.detail }}</small>
          </li>
        </ul>
      </section>

      <section class="ev-section">
        <h4>取数链路</h4>
        <StageProgress v-if="steps.length" :steps="steps" :live="false" />
        <p v-for="step in planList" :key="step.step" class="plan-line">
          {{ step.step }}. [{{ step.tool }}] {{ step.summary }}
        </p>
        <div v-for="(t, i) in traceList" :key="i" class="trace-line">
          <b>{{ t.tool }}</b> · {{ t.summary }}
          <small v-if="t.source"> · {{ t.source }}</small>
          <small v-if="t.row_count != null"> · {{ t.row_count }} 行</small>
          <small v-if="t.elapsed_ms != null"> · {{ t.elapsed_ms }} ms</small>
        </div>
        <p v-if="!steps.length && !planList.length && !traceList.length" class="muted-note">
          {{ mockEnabled ? '查询使用本地演示数据。' : '本次回答未返回取数链路记录。' }}
        </p>
      </section>

      <section class="ev-section">
        <h4>可复跑 SQL</h4>
        <template v-if="sqlText">
          <pre class="sql-code">{{ sqlText }}</pre>
          <button v-if="copyable" type="button" class="copy" @click="copySql">{{ copyLabel }}</button>
        </template>
        <p v-else class="muted-note">
          {{ mockEnabled ? '查询使用本地 CSV 数据，未执行 SQL。' : '本次回答未生成 SQL 语句。' }}
        </p>
      </section>
    </div>
  </details>
</template>

<style scoped>
/* Embedded Apple workbench tab mode */
.evidence-embedded {
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-size: 13px;
  color: var(--ink-sub, #3D5250);
  line-height: 1.6;
}
.audit-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 10px 14px;
  border-radius: 12px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
}
.audit-banner.teal {
  background: var(--teal-soft, rgba(8, 124, 120, 0.08));
  border-color: rgba(8, 124, 120, 0.16);
}
.audit-banner.amber {
  background: var(--amber-soft, rgba(178, 106, 30, 0.09));
  border-color: rgba(178, 106, 30, 0.2);
}
.banner-main {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.banner-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  font-weight: 600;
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
}
.pill-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  flex-shrink: 0;
}
.audit-banner.teal .banner-pill {
  background: rgba(8, 124, 120, 0.13);
  color: var(--teal, #087C78);
}
.audit-banner.teal .pill-dot {
  background: var(--apple-green, #34C759);
}
.audit-banner.amber .banner-pill {
  background: rgba(178, 106, 30, 0.14);
  color: var(--amber, #B26A1E);
}
.audit-banner.amber .pill-dot {
  background: #D97706;
}
.banner-desc {
  font-size: 12.5px;
  color: var(--ink-sub, #3D5250);
}
.guard-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  padding: 3px 10px;
  border-radius: var(--radius-pill, 999px);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--card-bg, #FFFEFA);
  color: var(--ink-sub, #3D5250);
}
.guard-pill.tone-ok {
  border-color: rgba(8, 124, 120, 0.2);
  color: var(--teal, #087C78);
}
.guard-pill.tone-failed {
  border-color: rgba(217, 56, 41, 0.25);
  background: var(--fault-bg, rgba(255, 59, 48, 0.08));
  color: var(--fault-ink, #D93829);
}
.guard-pill code {
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  font-size: 11px;
  color: var(--ink-muted, #617575);
}
.ev-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
@media (max-width: 860px) {
  .ev-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
.ev-card {
  overflow-wrap: anywhere;
  min-width: 0;
  padding: 12px 14px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: var(--radius-subcard, 14px);
  background: var(--card-bg, #FFFEFA);
}
.ev-card-head {
  flex-wrap: wrap;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.ev-card-head h4,
.ev-section h4 {
  margin: 0;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink, #192F32);
}
.ev-section h4 {
  margin-bottom: 4px;
}
.ev-count {
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
  font-variant-numeric: tabular-nums;
}
.meta-chips,
.filter-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-top: 8px;
}
.filter-label {
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
}
.chip {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 11.5px;
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  background: var(--surface-subtle, #F0EFE9);
  color: var(--ink-sub, #3D5250);
}
.chip-table {
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  background: var(--slate-soft, rgba(91, 107, 130, 0.1));
  border-color: rgba(91, 107, 130, 0.16);
  color: var(--slate, #5B6B82);
}
.chip-playbook {
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
  border-color: rgba(178, 106, 30, 0.18);
  color: var(--amber, #B26A1E);
}
.chip-filter {
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  color: var(--ink-sub, #3D5250);
}
.guard-detail-box {
  padding: 9px 11px;
  border-radius: 10px;
  border: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  background: var(--rail-bg, #F7F6F1);
  margin-bottom: 8px;
}
.guard-detail-box.tone-failed {
  border-color: rgba(217, 56, 41, 0.24);
  background: var(--fault-bg, rgba(255, 59, 48, 0.08));
}
.guard-detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  color: var(--ink, #192F32);
}
.guard-state {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--teal, #087C78);
}
.guard-detail-box.tone-failed .guard-state {
  color: var(--fault-ink, #D93829);
}
.guard-detail-text {
  margin-top: 3px;
  font-size: 12px;
  color: var(--ink-muted, #617575);
}
.trace-list {
  display: grid;
  gap: 6px;
  margin-top: 8px;
}
.evidence-embedded .trace-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  padding: 7px 10px;
  border-radius: 9px;
  background: var(--rail-bg, #F7F6F1);
  border: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
}
.trace-tool {
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  font-size: 12px;
  color: var(--ink, #192F32);
}
.trace-summary {
  color: var(--ink-sub, #3D5250);
  font-size: 12px;
}
.trace-meta {
  min-width: 0;
  flex-wrap: wrap;
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
}
.trace-source {
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  color: var(--slate, #5B6B82);
}
.trace-meta code {
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  color: var(--ink-muted, #617575);
}

/* Legacy <details> mode */
.execution {
  border-top: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  font-size: 13px;
  color: var(--ink-sub, #3D5250);
  line-height: 1.65;
}
.execution[open] {
  padding-bottom: 10px;
}
summary {
  cursor: pointer;
  padding: 9px 0;
  color: var(--ink, #192F32);
  font-weight: 500;
}
summary span {
  color: var(--ink-muted, #617575);
  float: right;
  font-weight: 400;
  font-size: 12px;
}
.evidence-sections {
  display: grid;
  gap: 12px;
  padding-top: 4px;
}
.uncertified-warn {
  margin: 4px 0 6px;
  padding: 6px 10px;
  border-radius: 8px;
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
  border: 1px solid rgba(178, 106, 30, 0.22);
  color: var(--amber, #B26A1E);
  font-size: 12px;
  font-weight: 600;
}
.metric-list,
.check-list {
  margin: 0;
  padding-left: 16px;
  display: grid;
  gap: 6px;
}
.evidence-embedded .metric-list {
  list-style: none;
  padding-left: 0;
}
.evidence-embedded .metric-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 6px;
  font-size: 12.5px;
}
.metric-name b {
  color: var(--ink, #192F32);
}
.metric-name small {
  margin-left: 3px;
  color: var(--ink-muted, #617575);
  font-size: 11.5px;
}
.metric-list code,
.formula-code {
  margin-left: 4px;
  padding: 2px 7px;
  border-radius: 6px;
  background: var(--surface-subtle, #F0EFE9);
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  font-size: 11.5px;
  color: var(--ink, #192F32);
}
.semantic-meta,
.muted-note,
.plan-line,
.trace-line {
  font-size: 12px;
  color: var(--ink-muted, #617575);
}
.semantic-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 4px;
}
.check-list {
  list-style: none;
  padding-left: 0;
  margin-top: 6px;
}
.check-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--ink-sub, #3D5250);
}
.check-list li b {
  color: var(--ink, #192F32);
  font-weight: 500;
}
.check-badge {
  padding: 1px 7px;
  border-radius: var(--radius-pill, 999px);
  background: rgba(52, 199, 89, 0.14);
  color: #1A7F37;
  font-size: 11px;
  font-weight: 600;
}
.check-list li.failed .check-badge {
  background: var(--fault-bg, rgba(255, 59, 48, 0.1));
  color: var(--fault-ink, #D93829);
}
.check-list li small {
  color: var(--ink-muted, #617575);
  font-size: 12px;
}
.sql-code {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  padding: 12px 14px;
  background: var(--rail-bg, #F7F6F1);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: 10px;
  color: var(--ink, #192F32);
  font-family: var(--font-mono, "SF Mono", "JetBrains Mono", Consolas, monospace);
  font-size: 12px;
  line-height: 1.62;
  margin: 0;
}
.execution .sql-code {
  margin: 4px 0 6px;
}
.copy {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: var(--teal, #087C78);
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
  border: 1px solid rgba(8, 124, 120, 0.2);
  border-radius: var(--radius-pill, 999px);
  padding: 3px 11px;
  font-size: 12px;
  font-weight: 500;
  transition: background-color 140ms ease, border-color 140ms ease, color 140ms ease;
}
.copy:not(:disabled):hover {
  background: rgba(8, 124, 120, 0.15);
  border-color: rgba(8, 124, 120, 0.32);
  color: var(--teal-hover, #066360);
}
.copy.copied {
  background: var(--teal, #087C78);
  border-color: var(--teal, #087C78);
  color: #FFFEFA;
}
.ev-read { margin: 8px 0 0; }
.ev-read b { display: block; margin-bottom: 4px; }
.scope-evidence p { margin: 0; }
.scope-evidence dl { display: flex; flex-wrap: wrap; gap: 8px 24px; margin: 8px 0 0; }
.scope-evidence dt { font-size: 12px; color: var(--ink-muted); }
.scope-evidence dd { margin: 0; font-variant-numeric: tabular-nums; color: var(--ink); }
.chip, .formula-code { max-width: 100%; }
</style>
