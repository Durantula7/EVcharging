<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import type { ChatTurnData, StageStep } from '@/api/models';
import StageProgress from './StageProgress.vue';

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
  no_nan_or_inf: '空值与异常浮点清洗',
  slot_range_valid: '时段区间校验 (1..96)',
  non_empty_or_honest: '结果完整性核验',
  facts_match_rows: '结论数值复核',
  boundary_enforced: '边界安全保护',
};

const sqlText = computed(() => {
  const traces = props.result.trace || [];
  return [
    ...new Set([props.result.sql, ...traces.map((t) => t.sql)].filter((v): v is string => !!v)),
  ].join('\n\n');
});

const steps = computed<StepWithMeta[]>(() => (props.result.steps || []) as StepWithMeta[]);
const traceList = computed(() => props.result.trace || []);
const planList = computed(() => props.result.plan || []);
const semantic = computed(() => props.result.semantic);
const checks = computed(() => props.result.checks || []);

const guardStep = computed<StepWithMeta | undefined>(() =>
  steps.value.find((s) => s.stage === 'guard'),
);

const isUncertified = computed(() => {
  if (typeof semantic.value?.certified === 'boolean') {
    return !semantic.value.certified;
  }
  const intent = props.result.intent;
  if (intent === 'explore' || intent === 'open_sql') return true;
  const hasAiSqlStep = steps.value.some((s) =>
    (s.tags ?? []).some((t) => t.includes('AI 生成 SQL') || t.includes('开放探索 SQL')),
  );
  if (hasAiSqlStep) return true;
  if (traceList.value.some((t) => t.strategy === 'llm')) return true;
  return false;
});

const guardStatusInfo = computed(() => {
  const g = guardStep.value;
  if (g) {
    if (g.status === 'failed') {
      return { tone: 'failed', label: g.title || '6 关 AST 安全护栏', state: '已拦截', detail: g.detail, tags: g.tags || [], ms: g.elapsed_ms };
    }
    if (g.status === 'skipped') {
      return { tone: 'muted', label: g.title || '6 关 AST 安全护栏', state: '无需校验', detail: g.detail, tags: g.tags || [], ms: g.elapsed_ms };
    }
    return { tone: 'ok', label: g.title || '6 关 AST 安全护栏', state: '已通过', detail: g.detail, tags: g.tags || [], ms: g.elapsed_ms };
  }
  if (sqlText.value) {
    return {
      tone: 'ok',
      label: '受控只读安全校验',
      state: isUncertified.value ? '只读执行' : '语义层编译',
      detail: isUncertified.value ? '仅允许白名单只读查询' : '由受控语义模板生成，免自由 SQL 风险',
      tags: ['只读 SELECT'],
      ms: undefined,
    };
  }
  return null;
});

const summaryCountText = computed(() => {
  if (steps.value.length) return `${steps.value.length} 步`;
  if (traceList.value.length) return `${traceList.value.length} 步`;
  if (sqlText.value || planList.value.length || semantic.value) return '展开详情';
  return props.mockEnabled ? '本地查询' : '无查询语句';
});

const filterEntries = computed(() => {
  const f = semantic.value?.filters;
  if (!f || typeof f !== 'object') return [];
  return Object.entries(f)
    .filter(([, v]) => v !== null && v !== undefined && v !== '')
    .map(([k, v]) => ({
      key: k,
      value: Array.isArray(v) ? v.join(', ') : String(v),
    }));
});

const filterText = computed(() =>
  filterEntries.value.map((e) => `${e.key}=${e.value}`).join('；'),
);

function checkLabel(name: string): string {
  return CHECK_LABELS[name] || name;
}

async function copySql() {
  if (!sqlText.value) return;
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
        <span class="banner-pill">{{ isUncertified ? 'AI 生成 SQL' : '认证语义口径' }}</span>
        <span class="banner-desc">
          {{
            isUncertified
              ? '模型生成 SQL，口径未经认证，请结合下方语句与明细复核'
              : '指标定义与取数口径已与平台指标目录对齐'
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
        <h4>可复跑 SQL</h4>
        <button
          v-if="sqlText"
          type="button"
          class="copy"
          :class="{ copied }"
          @click="copySql"
        >
          {{ copyLabel }}
        </button>
      </div>
      <pre v-if="sqlText" class="sql-code">{{ sqlText }}</pre>
      <p v-else class="muted-note">
        {{ mockEnabled ? '当前使用本地演示数据，未执行数据库 SQL。' : '本次回答未生成 SQL 语句。' }}
      </p>
    </section>

    <div class="ev-grid">
      <section class="ev-card">
        <div class="ev-card-head">
          <h4>认证指标与数据范围</h4>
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
              {{ item.key }}={{ item.value }}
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

    <section class="ev-card">
      <div class="ev-card-head">
        <h4>取数链路与执行 Trace</h4>
        <span class="ev-count">{{ summaryCountText }}</span>
      </div>
      <StageProgress v-if="steps.length" :steps="steps" :live="false" />
      <p v-for="step in planList" :key="step.step" class="plan-line">
        {{ step.step }}. [{{ step.tool }}] {{ step.summary }}
      </p>
      <div v-if="traceList.length" class="trace-list">
        <div v-for="(t, i) in traceList" :key="i" class="trace-line">
          <b class="trace-tool">{{ t.tool }}</b>
          <span class="trace-summary">{{ t.summary }}</span>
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
    </section>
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
          <button type="button" class="copy" @click="copySql">{{ copyLabel }}</button>
        </template>
        <p v-else class="muted-note">
          {{ mockEnabled ? '查询使用本地 CSV 数据，未执行 SQL。' : '本次回答未生成 SQL 语句。' }}
        </p>
      </section>
    </div>
  </details>
</template>

<style scoped>
/* Embedded flat workbench tab mode */
.evidence-embedded {
  display: flex;
  flex-direction: column;
  gap: 12px;
  font-size: 13px;
  color: #425957;
  line-height: 1.6;
}
.audit-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
  padding: 8px 12px;
  border-radius: 6px;
  border: 1px solid #d9e0db;
}
.audit-banner.teal {
  background: #f2f8f6;
  border-color: #c8dfd9;
}
.audit-banner.amber {
  background: #fff7eb;
  border-color: #ead0a5;
}
.banner-main {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.banner-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
}
.audit-banner.teal .banner-pill {
  background: #e1f3ee;
  color: #087c78;
}
.audit-banner.amber .banner-pill {
  background: #fae8cb;
  color: #9a5219;
}
.banner-desc {
  font-size: 12px;
  color: #425957;
}
.guard-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid #d9e0db;
  background: #fffefa;
  color: #425957;
}
.guard-pill.tone-ok {
  border-color: #c4ddd7;
  color: #087c78;
}
.guard-pill.tone-failed {
  border-color: #e4b5a6;
  background: #fdf2ee;
  color: #a7492f;
}
.guard-pill code {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  font-size: 11px;
  color: #617575;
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
  padding: 11px 13px;
  border: 1px solid #dfe6e2;
  border-radius: 6px;
  background: #fffefa;
}
.ev-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.ev-card-head h4,
.ev-section h4 {
  margin: 0;
  font-size: 12px;
  font-weight: 600;
  color: #294a47;
}
.ev-section h4 {
  margin-bottom: 4px;
}
.ev-count {
  font-size: 11px;
  color: #617575;
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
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
  font-size: 11px;
  color: #617575;
}
.chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 4px;
  font-size: 11px;
  border: 1px solid #dde4e0;
  background: #f6f8f6;
  color: #425957;
}
.chip-table {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  background: #f0f4fa;
  border-color: #ced9ec;
  color: #4c6494;
}
.chip-playbook {
  background: #fff6ea;
  border-color: #ebd2aa;
  color: #9a5219;
}
.chip-filter {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  color: #38514e;
}
.guard-detail-box {
  padding: 8px 10px;
  border-radius: 5px;
  border: 1px solid #dfe6e2;
  background: #f7faf8;
  margin-bottom: 8px;
}
.guard-detail-box.tone-failed {
  border-color: #e4b5a6;
  background: #fdf4f1;
}
.guard-detail-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: #192f32;
}
.guard-state {
  font-size: 11px;
  font-weight: 600;
  color: #087c78;
}
.guard-detail-box.tone-failed .guard-state {
  color: #a7492f;
}
.guard-detail-text {
  margin-top: 3px;
  font-size: 12px;
  color: #536865;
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
  padding: 6px 9px;
  border-radius: 5px;
  background: #f7f9f7;
  border: 1px solid #e4eae6;
}
.trace-tool {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
  color: #294a47;
}
.trace-summary {
  color: #425957;
  font-size: 12px;
}
.trace-meta {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 11px;
  color: #617575;
}
.trace-source {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  color: #637baa;
}
.trace-meta code {
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  color: #536865;
}

/* Legacy <details> mode */
.execution {
  border-top: 1px solid #d9e0db;
  font-size: 13px;
  color: #536865;
  line-height: 1.65;
}
.execution[open] {
  padding-bottom: 10px;
}
summary {
  cursor: pointer;
  padding: 9px 0;
  color: #435b58;
  font-weight: 500;
}
summary span {
  color: #607270;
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
  padding: 5px 9px;
  border-radius: 6px;
  background: #fff6e8;
  border: 1px solid #edd2a4;
  color: #965b18;
  font-size: 12px;
  font-weight: 600;
}
.metric-list,
.check-list {
  margin: 0;
  padding-left: 16px;
  display: grid;
  gap: 5px;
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
  font-size: 12px;
}
.metric-name small {
  margin-left: 3px;
  color: #617575;
  font-size: 11px;
}
.metric-list code,
.formula-code {
  margin-left: 4px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #f3f6f4;
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  font-size: 11.5px;
  color: #192f32;
}
.semantic-meta,
.muted-note,
.plan-line,
.trace-line {
  font-size: 12px;
  color: #536865;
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
  margin-top: 4px;
}
.check-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}
.check-badge {
  padding: 0 6px;
  border-radius: 999px;
  background: #eaf7f2;
  color: #155d5c;
  font-size: 11px;
  font-weight: 600;
}
.check-list li.failed .check-badge {
  background: #fdece7;
  color: #a7492f;
}
.check-list li small {
  color: #617575;
  font-size: 12px;
}
.sql-code {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  padding: 10px 12px;
  background: #f5f7f5;
  border: 1px solid #d9e0db;
  border-radius: 6px;
  color: #192f32;
  font-family: 'Cascadia Code', 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
  line-height: 1.55;
  margin: 0;
}
.execution .sql-code {
  margin: 4px 0 6px;
}
.copy {
  color: #087c78;
  background: #edf6f3;
  border: 1px solid #c8dfd9;
  border-radius: 5px;
  padding: 3px 10px;
  font-size: 12px;
  font-weight: 500;
}
.copy:not(:disabled):hover {
  background: #dcefe9;
  border-color: #75b9ad;
  color: #087c78;
}
.copy.copied {
  background: #087c78;
  border-color: #087c78;
  color: #ffffff;
}
</style>
