<script setup lang="ts">
import { computed } from 'vue';
import type { ChatProgress } from '@/api/models';

const props = defineProps<{ progress: ChatProgress[]; question?: string; live?: boolean; stages?: string[] }>();
defineEmits<{ cancel: [] }>();
const actor = {main: '主 Agent', data: '数据查询 Agent', tool: '工具', runtime: '系统'};
function actorName(name: ChatProgress['actor']) {
  if (name === 'data' && !props.stages?.some(s => ['data', 'data_plan', 'sql', 'sql_repair'].includes(s))) return '查询';
  if (name === 'main' && !props.stages?.includes('main')) return '对话';
  return actor[name];
}
const status = {running: '进行中', ok: '完成', failed: '失败', skipped: '跳过'};
const running = computed(() => props.progress.filter(p => p.status === 'running').length);
</script>

<template>
  <section class="progress" :class="{live}" aria-label="执行记录">
    <p v-if="question" class="progress-question">{{ question }}</p>
    <header v-if="live">
      <span role="status">{{ running ? running + ' 项正在执行' : '正在等待结果' }}</span>
      <button type="button" @click="$emit('cancel')">停止生成</button>
    </header>
    <ol v-if="progress.length" class="step-list">
      <li v-for="item of progress" :key="item.call_id" class="step-item" :class="item.status">
        <div class="headline">
          <span class="actor">{{ actorName(item.actor) }}</span>
          <strong>{{ item.title }}</strong>
          <span>{{ status[item.status] }}</span>
          <span v-if="item.duration_ms != null" class="time">{{ item.duration_ms }} ms</span>
          <span v-else-if="item.elapsed_ms != null" class="time">累计 {{ item.elapsed_ms }} ms</span>
        </div>
        <p v-if="item.detail && item.detail !== item.title">{{ item.detail }}</p>
      </li>
    </ol>
  </section>
</template>

<style scoped>
.progress { min-width:0; overflow-wrap:anywhere; color:var(--ink-sub); font-size:12px; }
.live { border-radius:14px; padding:14px; background:var(--card-bg); border:1px solid var(--rule); }
.progress-question { margin:0 0 10px; font-size:14px; color:var(--ink); }
header,.headline { display:flex; align-items:baseline; gap:6px; flex-wrap:wrap }
header { justify-content:space-between; color:var(--teal); align-items:center }
button { border:1px solid var(--rule); border-radius:20px; color:var(--ink); padding:6px 12px; }
.step-list { padding:0 0 0 6px; margin:6px 0 0; list-style:none; }
.step-item { position:relative; padding:4px 0 8px 13px; border-left:1px solid var(--rule); }
.step-item:last-child { border-color:transparent; padding-bottom:0 }
.step-item:before { content:''; border-radius:50%; width:7px; height:7px; background:var(--teal);
  position:absolute; top:10px; left:-4px; }
.failed:before { background:#a2571e; }
.running:before { box-shadow:0 0 0 3px #11897926; }
.skipped:before { background:var(--ink-sub); }
.headline strong { flex:1; min-width:6em; color:var(--ink); }
.failed,.failed strong { color:#a2571e; }
.step-item p { margin:3px 0 0; line-height:1.55; }
.time { font-variant-numeric: tabular-nums; }
.actor { color:var(--teal); }
</style>
