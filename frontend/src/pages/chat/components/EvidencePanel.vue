<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue';
import type { ChatTurnData } from '@/api/models';
import StageProgress from './StageProgress.vue';

const props = defineProps<{
  result: ChatTurnData;
  mockEnabled?: boolean;
}>();

const copyLabel = ref('复制 SQL');
let resetTimer: number | undefined;

const sqlText = computed(() => {
  const traces = props.result.trace || [];
  return [
    ...new Set([props.result.sql, ...traces.map((t) => t.sql)].filter((v): v is string => !!v)),
  ].join('\n\n');
});

const steps = computed(() => props.result.steps || []);
const traceList = computed(() => props.result.trace || []);
const planList = computed(() => props.result.plan || []);
const semantic = computed(() => props.result.semantic);
const checks = computed(() => props.result.checks || []);

const isUncertified = computed(
  () => props.result.mode === 'explore' || semantic.value?.certified === false,
);

const summaryCountText = computed(() => {
  if (steps.value.length) return `${steps.value.length} 步`;
  if (traceList.value.length) return `${traceList.value.length} 步`;
  if (sqlText.value || planList.value.length || semantic.value) return '展开详情';
  return props.mockEnabled ? '本地查询' : '无查询语句';
});

const filterText = computed(() => {
  const f = semantic.value?.filters;
  if (!f || typeof f !== 'object') return '';
  const entries = Object.entries(f).filter(([, v]) => v !== null && v !== undefined && v !== '');
  return entries.map(([k, v]) => `${k}=${Array.isArray(v) ? v.join(',') : String(v)}`).join('；');
});

async function copySql() {
  try {
    await navigator.clipboard.writeText(sqlText.value);
    copyLabel.value = '已复制';
  } catch {
    copyLabel.value = '请选中语句手动复制';
  }
  window.clearTimeout(resetTimer);
  resetTimer = window.setTimeout(() => {
    copyLabel.value = '复制 SQL';
  }, 2400);
}

watch(
  () => props.result,
  () => {
    copyLabel.value = '复制 SQL';
  },
);

onUnmounted(() => {
  window.clearTimeout(resetTimer);
});
</script>

<template>
  <details class="execution">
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
            <span>{{ c.passed ? '通过' : '告警' }}</span>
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
          <pre>{{ sqlText }}</pre>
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
.ev-section h4 {
  margin: 0 0 4px;
  font-size: 12px;
  font-weight: 600;
  color: #294a47;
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
  gap: 3px;
}
.metric-list code {
  margin-left: 6px;
  padding: 1px 5px;
  border-radius: 4px;
  background: #f3f6f4;
  font-size: 12px;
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
  margin-top: 6px;
}
.check-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}
.check-list li span {
  padding: 0 6px;
  border-radius: 999px;
  background: #eaf7f2;
  color: #155d5c;
  font-size: 11px;
}
.check-list li.failed span {
  background: #fdece7;
  color: #a7492f;
}
pre {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  padding: 10px 12px;
  background: #f5f7f5;
  border: 1px solid #d9e0db;
  border-radius: 6px;
  color: #192f32;
  font-size: 12px;
  margin: 4px 0 6px;
}
.copy {
  color: #087c78;
  background: #edf6f3;
  border: 1px solid #c8dfd9;
  border-radius: 6px;
  padding: 3px 10px;
  font-size: 12px;
}
</style>
