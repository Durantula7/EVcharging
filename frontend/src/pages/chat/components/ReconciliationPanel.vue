<script setup lang="ts">
import { computed } from 'vue';
import type {
  ReconciliationDifference,
  ReconciliationItem,
  ReconciliationProof,
  ReconciliationReport,
  ReconciliationStatus,
} from '@/api/models';

const props = defineProps<{ report: ReconciliationReport }>();

const STATUS_LABEL: Record<ReconciliationStatus, string> = {
  equal: '一致',
  equal_with_rounding: '舍入内一致',
  different: '存在差异',
  observed_only: '仅观察值',
  incomplete: '未完成',
};

const KIND_LABEL: Record<string, string> = {
  value: '数值不同',
  null: 'NULL/非空不同',
  type: '类型不同',
  rounding: '浮点舍入差异',
  missing_left: '左侧缺字段',
  missing_right: '右侧缺字段',
  missing_in_right: '右侧缺少该键',
  extra_in_right: '右侧多出该键',
  duplicate_key: '业务键重复',
  multiset: '行多重集差异',
};

const ITEM_KIND_LABEL: Record<string, string> = {
  standard: '标准口径',
  custom_sql: '自定义 SQL',
  business_result: '业务结论',
  realtime_channel: '实时 × 离线同窗',
  forecast_channel: '预测实测基准',
};

const title = computed(() => STATUS_LABEL[props.report.status] ?? props.report.status);
const differences = computed(() => props.report.differences ?? []);
const summary = computed(() => props.report.summary ?? {});

function statusClass(status: string) {
  return `recon-status-${status}`;
}

function itemStatusLabel(status: string) {
  return STATUS_LABEL[status as ReconciliationStatus] ?? status;
}

function itemTitle(item: ReconciliationItem, index: number) {
  const tableText = item.tables?.length ? ` · ${item.tables.join(' / ')}` : '';
  const kind = item.label || (item.kind ? ITEM_KIND_LABEL[item.kind] ?? item.kind : '');
  return `对账项 ${index + 1}${kind ? ` · ${kind}` : ''}${tableText}`;
}

function proofText(proof: ReconciliationProof | undefined | null) {
  if (!proof) return '缺少同源 / 同批次证明';
  if (proof.type === 'batch') return '同批次（Spark 批次一致）';
  const sid = proof.snapshot_id ?? '';
  return sid ? `同源快照 ${sid.slice(0, 22)}…` : '同源快照';
}

function keyText(key: Record<string, unknown> | undefined) {
  if (!key || !Object.keys(key).length) return '—';
  return Object.entries(key).map(([k, v]) => `${k}=${String(v)}`).join(', ');
}

function valueText(value: unknown) {
  if (value === null || value === undefined) return 'NULL';
  if (typeof value === 'number') {
    return Number.isFinite(value) ? String(value) : String(value);
  }
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function diffKind(diff: ReconciliationDifference) {
  return diff.kind ? (KIND_LABEL[diff.kind] ?? diff.kind) : '差异';
}
</script>

<template>
  <section
    class="recon-panel apple-card"
    :class="{ 'recon-panel-attention': report.status === 'incomplete' || report.status === 'observed_only' || !report.comparable }"
    aria-label="双库对账结果"
    data-testid="reconciliation-panel"
  >
    <header class="recon-header">
      <div>
        <span class="recon-kicker">双库对账</span>
        <h3 class="recon-title">
          MySQL × Hive · {{ title }}
          <span v-if="summary.items && summary.items > 1" class="recon-count">{{ summary.items }} 项</span>
        </h3>
      </div>
      <span class="recon-badge" :class="statusClass(report.status)">{{ title }}</span>
    </header>

    <p
      v-if="report.status === 'incomplete' || report.status === 'observed_only' || !report.comparable"
      class="recon-alert"
      role="alert"
      data-testid="reconciliation-alert"
    >
      对账未完成：当前结果不能视为 MySQL 与 Hive 已核对一致，请查看未完成项与失败原因。
    </p>
    <p class="recon-message">{{ report.message }}</p>
    <p v-if="report.scope_note" class="recon-note">{{ report.scope_note }}</p>

    <dl v-if="summary.items" class="recon-summary" aria-label="对账摘要">
      <div>
        <dt>对账项</dt>
        <dd>{{ summary.items }}</dd>
      </div>
      <div>
        <dt>MySQL 行数</dt>
        <dd>{{ summary.left_rows ?? 0 }}</dd>
      </div>
      <div>
        <dt>Hive 行数</dt>
        <dd>{{ summary.right_rows ?? 0 }}</dd>
      </div>
      <div>
        <dt>差异行</dt>
        <dd>{{ summary.mismatched_rows ?? 0 }}</dd>
      </div>
    </dl>

    <div class="recon-items">
      <article v-for="(item, idx) in report.items" :key="item.id || idx" class="recon-item">
        <header class="recon-item-head">
          <strong>{{ itemTitle(item, idx) }}</strong>
          <span class="recon-item-status" :class="statusClass(item.status)">
            {{ itemStatusLabel(item.status) }}
          </span>
        </header>

        <div class="recon-reads">
          <span v-for="read in item.reads ?? []" :key="`${read.engine}-${read.read_id || idx}`" class="recon-read">
            <b>{{ read.engine === 'mysql' ? 'MySQL' : read.engine === 'hive' ? 'Hive' : read.engine || '未知' }}</b>
            <template v-if="read.read_id"> · {{ read.read_id }}</template>
            <template v-if="read.status"> · {{ read.status }}</template>
          </span>
        </div>

        <div class="recon-proof">证明：{{ proofText(item.proof) }}</div>

        <div v-if="item.comparable && item.summary" class="recon-item-summary">
          行数 {{ item.summary.rows_left ?? 0 }} / {{ item.summary.rows_right ?? 0 }} ·
          匹配键 {{ item.summary.matched_keys ?? 0 }} ·
          差异 {{ item.summary.mismatched_rows ?? 0 }}
          <template v-if="item.summary.precision_differences">
            · 舍入差 {{ item.summary.precision_differences }}（最大绝对差 {{ item.summary.max_abs_diff ?? 0 }}）
          </template>
          <template v-if="item.summary.missing_in_right"> · 右侧缺 {{ item.summary.missing_in_right }} 行</template>
          <template v-if="item.summary.extra_in_right"> · 右侧多 {{ item.summary.extra_in_right }} 行</template>
        </div>
      </article>
    </div>

    <div v-if="differences.length" class="recon-diffs">
      <div class="recon-diffs-head">
        <h4>差异明细</h4>
        <span>展示前 {{ differences.length }} 条</span>
      </div>
      <div class="recon-diff-scroll">
        <table class="recon-diff-table">
          <thead>
            <tr>
              <th>业务键</th>
              <th>字段</th>
              <th>MySQL</th>
              <th>Hive</th>
              <th>差异类型</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(diff, idx) in differences" :key="idx">
              <td>{{ keyText(diff.key) }}</td>
              <td>{{ diff.field || '—' }}</td>
              <td>{{ valueText(diff.left) }}</td>
              <td>{{ valueText(diff.right) }}</td>
              <td>{{ diffKind(diff) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </section>
</template>

<style scoped>
.recon-panel {
  padding: 14px 18px 16px;
  font-size: 13px;
  color: var(--ink, #192F32);
}
.recon-panel-attention {
  border-color: rgba(190, 90, 35, 0.35);
  background: #fffaf2;
}
.recon-alert {
  margin: 10px 0 0;
  padding: 8px 10px;
  border-radius: 9px;
  color: #8b4918;
  background: #fff1dc;
  border: 1px solid rgba(190, 120, 30, 0.24);
  font-weight: 600;
  line-height: 1.55;
}
.recon-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.recon-kicker {
  display: block;
  color: var(--ink-sub, #617477);
  font-size: 11px;
  letter-spacing: .08em;
  text-transform: uppercase;
  margin-bottom: 3px;
}
.recon-title {
  margin: 0;
  font-size: 14.5px;
  font-weight: 600;
}
.recon-count {
  margin-left: 6px;
  font-size: 12px;
  font-weight: 400;
  color: var(--ink-sub, #617477);
}
.recon-badge,
.recon-item-status {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  padding: 2px 9px;
  font-size: 11.5px;
  font-weight: 600;
  white-space: nowrap;
  background: rgba(8, 124, 120, .1);
  color: var(--teal, #087c78);
}
.recon-status-equal_with_rounding,
.recon-status-observed_only {
  background: rgba(190, 130, 30, .12);
  color: #8a5b12;
}
.recon-status-different,
.recon-status-incomplete {
  background: rgba(190, 60, 50, .1);
  color: #a33a31;
}
.recon-message {
  margin: 8px 0 0;
  line-height: 1.6;
}
.recon-note {
  margin: 4px 0 0;
  color: var(--ink-sub, #617477);
  font-size: 12px;
  line-height: 1.55;
}
.recon-summary {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 20px;
  margin: 10px 0 0;
  padding: 8px 10px;
  border-radius: 10px;
  background: rgba(25, 47, 50, .035);
}
.recon-summary div {
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.recon-summary dt {
  color: var(--ink-sub, #617477);
  font-size: 12px;
}
.recon-summary dd {
  margin: 0;
  font-weight: 600;
  font-variant-numeric: tabular-nums;
}
.recon-items {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
}
.recon-item {
  padding: 9px 10px;
  border: 1px solid var(--rule, rgba(25, 47, 50, .09));
  border-radius: 10px;
}
.recon-item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.recon-item-head strong {
  font-size: 12.5px;
  font-weight: 600;
}
.recon-reads {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 12px;
  margin-top: 5px;
  color: var(--ink-sub, #617477);
  font-size: 12px;
}
.recon-proof,
.recon-item-summary {
  margin-top: 4px;
  color: var(--ink-sub, #617477);
  font-size: 12px;
  line-height: 1.55;
}
.recon-diffs {
  margin-top: 12px;
}
.recon-diffs-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
}
.recon-diffs-head h4 {
  margin: 0;
  font-size: 12.5px;
  font-weight: 600;
}
.recon-diffs-head span {
  color: var(--ink-sub, #617477);
  font-size: 11.5px;
}
.recon-diff-scroll {
  margin-top: 6px;
  overflow: auto;
  max-height: 220px;
  border: 1px solid var(--rule, rgba(25, 47, 50, .09));
  border-radius: 8px;
}
.recon-diff-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.recon-diff-table th,
.recon-diff-table td {
  padding: 5px 8px;
  border-bottom: 1px solid var(--rule, rgba(25, 47, 50, .07));
  text-align: left;
  vertical-align: top;
}
.recon-diff-table th {
  position: sticky;
  top: 0;
  background: #f5f7f4;
  color: var(--ink-sub, #617477);
  font-weight: 600;
  white-space: nowrap;
}
.recon-diff-table tr:last-child td {
  border-bottom: 0;
}
</style>
