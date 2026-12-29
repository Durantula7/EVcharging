<script setup lang="ts">
import Icon from '@/components/layout/Icon.vue';
import { topicQuestions, questions } from '../questions';

export type WelcomeOverviewItem = {
  key: string;
  label: string;
  value: string;
  unit: string;
  formula: string;
};

withDefaults(
  defineProps<{
    effectiveDate: string;
    overviewItems: WelcomeOverviewItem[];
    isStreaming?: boolean;
    overviewPending?: boolean;
    overviewError?: string;
  }>(),
  {
    isStreaming: false,
    overviewPending: false,
    overviewError: '',
  },
);

const emit = defineEmits<{
  (e: 'ask', question: string): void;
  (e: 'retryOverview'): void;
}>();
</script>

<template>
  <div class="welcome-canvas wb-enter">
    <section v-if="overviewPending || overviewError || overviewItems.some(i => i.value && i.value !== '—')"
      class="overview-strip apple-card" aria-label="全市运行概览">
      <div class="strip-head">
        <h3>全市运行概览</h3>
        <div class="strip-meta">
          <button
            v-if="overviewError"
            type="button"
            class="strip-retry"
            @click="emit('retryOverview')"
          >
            {{ overviewError }} · 重试
          </button>
          <span class="strip-date">{{ effectiveDate }}</span>
        </div>
      </div>
      <dl v-if="!overviewError || overviewPending" class="kpi-grid" :class="{ loading: overviewPending }">
        <div v-for="item in overviewItems" :key="item.key" class="kpi-cell" :title="item.formula">
          <dt>{{ item.label }}</dt>
          <dd>
            <span>{{ item.value }}</span>
            <small v-if="item.unit">{{ item.unit }}</small>
          </dd>
        </div>
      </dl>
    </section>

    <div class="welcome-intro">
      <h4>上海充电运行问数</h4>
      <p>可以直接问指标含义，也可以查询历史负荷和预测风险，再接着追问。</p>
    </div>

    <div class="starter-columns">
      <section class="starter-group apple-card" aria-label="精选分析示例">
        <div class="group-head">
          <Icon name="bars" :size="15" />
          <h5>精选示例</h5>
          <span>按地区和时段查询</span>
        </div>
        <div class="starter-list">
          <button
            v-for="item in questions"
            :key="item.text"
            type="button"
            class="starter-card"
            :disabled="isStreaming"
            @click="emit('ask', item.text)"
          >
            <span class="starter-icon teal">
              <Icon :name="item.icon" :size="15" />
            </span>
            <span class="starter-copy">
              <strong>{{ item.label }}</strong>
              <span>{{ item.text }}</span>
            </span>
            <Icon name="arrow" :size="14" class="starter-arrow" />
          </button>
        </div>
      </section>

      <section class="starter-group apple-card" aria-label="专题分析">
        <div class="group-head">
          <Icon name="layers" :size="15" />
          <h5>专题分析</h5>
          <span>对比、预测与诊断</span>
        </div>
        <div class="starter-list">
          <button
            v-for="topic in topicQuestions"
            :key="topic.key"
            type="button"
            class="starter-card topic"
            :disabled="isStreaming"
            @click="emit('ask', topic.text)"
          >
            <span class="starter-icon amber">
              <Icon :name="topic.icon" :size="15" />
            </span>
            <span class="starter-copy">
              <strong>{{ topic.label }}</strong>
              <span>{{ topic.text }}</span>
            </span>
            <Icon name="arrow" :size="14" class="starter-arrow" />
          </button>
        </div>
      </section>
    </div>
  </div>
</template>

<style scoped>
.apple-card {
  background: var(--card-bg, #fffefa);
  border: 1px solid var(--rule, rgba(25, 47, 50, 0.09));
  border-radius: var(--radius-card, 18px);
  box-shadow: var(--shadow-card, 0 1px 2px rgba(25, 47, 50, 0.04), 0 6px 20px rgba(25, 47, 50, 0.04));
}

.wb-enter {
  animation: wb-fade-slide 180ms cubic-bezier(0.22, 1, 0.36, 1) both;
}

@keyframes wb-fade-slide {
  from {
    opacity: 0;
    transform: translateY(4px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

.welcome-canvas {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
  overflow: auto;
  padding: clamp(16px, 2vw, 24px);
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.overview-strip {
  flex-shrink: 0;
  padding: 16px 20px 18px;
}

.strip-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 14px;
}

.strip-head h3 {
  margin: 0;
  font-size: 14.5px;
  font-weight: 600;
  color: var(--ink, #192f32);
  letter-spacing: -0.01em;
}

.strip-meta {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.strip-retry {
  font-size: 11.5px;
  font-weight: 500;
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
  background: var(--fault-bg, rgba(255, 59, 48, 0.08));
  color: var(--fault-ink, #d93829);
  border: 1px solid rgba(217, 56, 41, 0.22);
}

.strip-date {
  font-size: 12px;
  color: var(--ink-muted, #617575);
  padding: 2px 9px;
  border-radius: var(--radius-pill, 999px);
  background: var(--surface-subtle, #f0efe9);
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0;
  transition: opacity 150ms ease;
}

.kpi-grid.loading {
  opacity: 0.72;
}

.kpi-cell {
  padding: 2px 16px;
  border-left: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  min-width: 0;
}

.kpi-cell:first-child {
  padding-left: 0;
  border-left: none;
}

.kpi-cell dt {
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-muted, #617575);
  margin-bottom: 5px;
}

.kpi-cell dd {
  font-size: clamp(19px, 1.5vw, 23px);
  font-weight: 600;
  line-height: 1.25;
  color: var(--ink, #192f32);
  letter-spacing: -0.02em;
}

.kpi-cell dd small {
  margin-left: 4px;
  font-size: 12px;
  font-weight: 400;
  color: var(--ink-muted, #617575);
}

.welcome-intro {
  flex-shrink: 0;
  padding: 2px 2px 0;
}

.welcome-intro h4 {
  margin: 0 0 4px;
  font-size: 16px;
  font-weight: 600;
  color: var(--ink, #192f32);
  letter-spacing: -0.015em;
}

.welcome-intro p {
  margin: 0;
  font-size: 13px;
  color: var(--ink-muted, #617575);
  line-height: 1.6;
}

.starter-columns {
  flex-shrink: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 16px;
}

.starter-group {
  padding: 15px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.group-head {
  display: flex;
  align-items: center;
  gap: 7px;
  padding-bottom: 9px;
  border-bottom: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  color: var(--ink, #192f32);
}

.group-head h5 {
  margin: 0;
  font-size: 13.5px;
  font-weight: 600;
}

.group-head span {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--ink-muted, #617575);
}

.starter-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.starter-card {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  text-align: left;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--rule-soft, rgba(25, 47, 50, 0.06));
  background: var(--rail-bg, #f7f6f1);
  color: var(--ink, #192f32);
  white-space: normal;
  line-height: 1.45;
  cursor: pointer;
  transition: background-color 140ms ease, border-color 140ms ease;
}

.starter-card:not(:disabled):hover {
  border-color: rgba(8, 124, 120, 0.3);
  background: var(--teal-soft, rgba(8, 124, 120, 0.09));
}

.starter-card.topic:not(:disabled):hover {
  border-color: rgba(178, 106, 30, 0.3);
  background: var(--amber-soft, rgba(178, 106, 30, 0.1));
}

.starter-icon {
  width: 28px;
  height: 28px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  margin-top: 1px;
}

.starter-icon.teal {
  background: rgba(8, 124, 120, 0.1);
  color: var(--teal, #087c78);
}

.starter-icon.amber {
  background: rgba(178, 106, 30, 0.12);
  color: var(--amber, #b26a1e);
}

.starter-copy {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1 1 auto;
}

.starter-copy strong {
  font-size: 13px;
  font-weight: 600;
  color: var(--ink, #192f32);
}

.starter-copy span {
  font-size: 12px;
  color: var(--ink-muted, #617575);
  overflow-wrap: anywhere;
}

.starter-arrow {
  flex-shrink: 0;
  margin-top: 6px;
  color: var(--ink-muted, #617575);
  opacity: 0.6;
}

.starter-card:not(:disabled):hover .starter-arrow {
  color: var(--teal, #087c78);
  opacity: 1;
}

.starter-card.topic:not(:disabled):hover .starter-arrow {
  color: var(--amber, #b26a1e);
  opacity: 1;
}

@media (max-width: 960px) {
  .kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    row-gap: 12px;
  }
  .kpi-cell:nth-child(3) {
    padding-left: 0;
    border-left: none;
  }
  .starter-columns {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 560px) {
  .welcome-canvas {
    padding: 12px;
    gap: 14px;
  }
  .overview-strip {
    padding: 14px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .wb-enter {
    animation: none;
  }
  .starter-card,
  .kpi-grid {
    transition: none;
  }
}
</style>
