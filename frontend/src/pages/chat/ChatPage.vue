<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { request } from '@/api/request';
import { format, type Card, type ChatLink, type Overview } from '@/api/models';
import { useChatThreadStore, type TurnNode, type TurnViewPatch } from '@/stores/chatThread';
import { useDashboardStore } from '@/stores/dashboard';
import Icon from '@/components/layout/Icon.vue';
import QuestionMap from '@/components/map/QuestionMap.vue';
import AgentPausePanel from './components/AgentPausePanel.vue';
import type { DatumClickPayload } from './components/ChartCanvas.vue';
import DataThread from './components/DataThread.vue';
import EvidencePanel from './components/EvidencePanel.vue';
import ModeToggle from './components/ModeToggle.vue';
import ResultView from './components/ResultView.vue';
import StageProgress from './components/StageProgress.vue';
import { playbooks, questions } from './questions';

const route = useRoute();
const router = useRouter();
const store = useDashboardStore();
const chatThread = useChatThreadStore();

const draft = ref('');
const drawer = ref<'all' | 'saved' | null>(null);
const editor = ref<HTMLTextAreaElement>();
const messages = ref<HTMLElement>();
const mapOverride = ref<ChatLink | null>(null);
const previewView = ref<TurnViewPatch | undefined>(undefined);

const summary = ref<Record<string, Card>>({});
const overviewError = ref('');
const stats = [
  ['grid_count', '网格总数'],
  ['pile_count', '充电桩数'],
  ['energy_kwh', '日充电量'],
  ['load_ratio', '日均负载率'],
];

let disposed = false;

chatThread.syncModeStorageIfNeeded();

watch(
  () => store.mockEnabled,
  () => {
    mapOverride.value = null;
    previewView.value = undefined;
    chatThread.syncModeStorageIfNeeded();
  },
  { immediate: true },
);

watch(
  () => chatThread.activeId,
  () => {
    mapOverride.value = null;
    previewView.value = undefined;
  },
);

const sessionThread = computed(() => chatThread.tree(chatThread.session));
const activeNode = computed(() => chatThread.activeNode);
const shown = computed(() => chatThread.shown);
const reviewing = computed(
  () => !chatThread.pending && !activeNode.value && Boolean(chatThread.preview),
);
const resultTitle = computed(
  () => activeNode.value?.question || (reviewing.value ? questions[0].text : ''),
);
const turnDate = computed(() => activeNode.value?.date || chatThread.date);
const effectiveLink = computed(() => mapOverride.value ?? shown.value?.link ?? null);

const selectedDate = computed({
  get: () => chatThread.date,
  set: (val: string) => chatThread.setDate(val),
});

const suggestions = computed(() =>
  activeNode.value?.result.follow_up_questions?.length
    ? activeNode.value.result.follow_up_questions.slice(0, 3)
    : questions
        .filter((item) => item.text !== activeNode.value?.question)
        .slice(0, 2)
        .map((item) => item.text),
);

const historyItems = computed<TurnNode[]>(() => {
  const ordered = chatThread.order
    .map((id) => chatThread.nodes[id])
    .filter((n): n is TurnNode => Boolean(n));
  const filtered = drawer.value === 'all' ? ordered : ordered.filter((n) => n.favorite);
  return filtered.reverse();
});

watch(
  turnDate,
  async (day, _, cleanup) => {
    let cancelled = false;
    cleanup(() => {
      cancelled = true;
    });
    summary.value = {};
    overviewError.value = '';
    try {
      const { data } = await request<Overview>('/history/overview', { date: day, slot: 0 });
      if (!cancelled) summary.value = Object.fromEntries(data.kpis.map((item) => [item.key, item]));
    } catch {
      if (!cancelled) overviewError.value = '全市指标暂不可用';
    }
  },
  { immediate: true },
);

// Only the explicitly local, CSV-backed demo has a preview. Never submit to the real agent on page load.
watch(
  [() => chatThread.date, () => chatThread.activeId, () => chatThread.pending, () => store.mockEnabled],
  ([day, activeId, pending, mockEnabled]) => {
    if (!mockEnabled || activeId || pending || route.query.q || chatThread.error) return;
    void chatThread.loadPreview(questions[0].text, day);
  },
  { immediate: true },
);

function scrollTop() {
  nextTick(() => {
    if (messages.value) messages.value.scrollTop = 0;
  });
}

function startOver() {
  if (chatThread.pending) return;
  mapOverride.value = null;
  previewView.value = undefined;
  draft.value = '';
  drawer.value = null;
  chatThread.startOver();
  nextTick(() => editor.value?.focus());
}

function openTurn(id: string) {
  if (chatThread.pending) return;
  mapOverride.value = null;
  drawer.value = null;
  chatThread.open(id);
  scrollTop();
}

function forkTurn(id: string) {
  if (chatThread.pending || chatThread.pause) return;
  mapOverride.value = null;
  chatThread.fork(id);
  nextTick(() => editor.value?.focus());
}

async function askQuestion(text: string) {
  const q = text.trim();
  if (!q || chatThread.pending || chatThread.pause) return;
  mapOverride.value = null;
  drawer.value = null;
  draft.value = '';
  scrollTop();
  const res = await chatThread.ask(q);
  if (!disposed && !res && chatThread.error) {
    draft.value = q;
  }
  if (!disposed) {
    scrollTop();
  }
}

async function onResume(choice: { choiceId?: string; text?: string }) {
  mapOverride.value = null;
  await chatThread.resume(choice);
  if (!disposed) scrollTop();
}

async function reaskInExplore() {
  mapOverride.value = null;
  await chatThread.reaskInExplore();
  if (!disposed) scrollTop();
}

async function retryFailed() {
  const res = await chatThread.retryFailed();
  if (!disposed && res) {
    draft.value = '';
  }
}

function onUpdateView(patch: TurnViewPatch) {
  if (chatThread.activeId) {
    chatThread.setView(chatThread.activeId, patch);
    return;
  }
  previewView.value = {
    ...previewView.value,
    ...patch,
    encoding: patch.encoding
      ? { ...previewView.value?.encoding, ...patch.encoding }
      : previewView.value?.encoding,
  };
}

function onDatumClick(payload: DatumClickPayload) {
  const base: ChatLink = shown.value?.link
    ? { ...shown.value.link }
    : { page: 'history', date: turnDate.value, slot: 0, metric: 'energy_kwh' };
  if (payload.grid_id) {
    base.grid_id = payload.grid_id;
  } else {
    delete base.grid_id;
  }
  if (payload.district) {
    base.focus = payload.district;
  }
  if (payload.street) {
    base.street = payload.street;
  } else if (payload.district && !payload.grid_id) {
    delete base.street;
  }
  mapOverride.value = base;
}

function handleKey(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    void askQuestion(draft.value);
  }
}

watch(
  () => route.query.q,
  (q) => {
    if (typeof q === 'string' && q.trim() && route.name === 'chat') {
      void askQuestion(q);
      void router.replace({ path: '/chat' });
    }
  },
  { immediate: true },
);

onUnmounted(() => {
  disposed = true;
});
</script>

<template>
  <main class="chat" @keydown.esc="drawer = null">
    <section aria-label="查询地图" class="map-slot">
      <QuestionMap :date="turnDate" :link="effectiveLink" />
    </section>

    <section class="workbench chat-stage" aria-label="智能问数">
      <div class="top-tools">
        <div>
          <RouterLink :to="'/' + store.lastPage" title="返回大屏">
            <Icon name="back" :size="16" /><span>返回大屏</span>
          </RouterLink>
          <button type="button" class="new" :disabled="!!chatThread.pending" @click="startOver">
            <Icon name="new" :size="16" />新对话
          </button>
        </div>
        <h2>智能问数</h2>
        <div>
          <ModeToggle
            :mode="chatThread.mode"
            :disabled="!!chatThread.pending || !!chatThread.pause"
            :is-boundary="shown?.status === 'boundary'"
            @change="chatThread.setMode($event)"
            @reask-explore="reaskInExplore"
          />
          <button type="button" aria-label="历史记录" @click="drawer = 'all'">
            <Icon name="history" :size="16" />历史记录
          </button>
          <button type="button" aria-label="收藏夹" @click="drawer = 'saved'">
            <Icon name="save" :size="16" />收藏夹
          </button>
        </div>
      </div>

      <div class="messages evidence" ref="messages" aria-live="polite">
        <div class="city-summary">
          <div class="row">
            <span>全市概览</span><small>{{ overviewError || turnDate }}</small>
          </div>
          <dl>
            <div v-for="[key, label] in stats" :key="key" :title="summary[key]?.formula">
              <dt>{{ label }}</dt>
              <dd>
                {{ format(summary[key]?.value, summary[key]?.unit, 0)
                }}<small v-if="summary[key]?.unit && summary[key].unit !== 'ratio'">{{
                  summary[key].unit
                }}</small>
              </dd>
            </div>
          </dl>
        </div>

        <div v-if="chatThread.pending || chatThread.previewBusy" class="loading" role="status">
          <p v-if="chatThread.pending">{{ chatThread.pending.question }}</p>
          <span>{{ chatThread.pending ? '正在分析与取数…' : '正在读取数据…' }}</span>
          <StageProgress
            v-if="chatThread.pending"
            :steps="chatThread.pending.steps"
            :live="true"
            @abort="chatThread.abortPending()"
          />
        </div>

        <article v-else-if="shown" class="analysis" :key="chatThread.activeId || chatThread.date">
          <div class="question">
            <span>{{ resultTitle }}</span>
          </div>
          <div class="speaker">
            <Icon name="chat" :size="17" />沪电助手
            <small v-if="reviewing">本地示例</small>
            <time v-else>{{ activeNode?.time }}</time>
            <small v-if="shown.mode === 'explore'" class="mode-badge explore">探索模式</small>
            <small v-if="shown.status === 'boundary'" class="mode-badge boundary">严谨边界</small>
          </div>
          <p class="conclusion">{{ shown.answer }}</p>

          <div v-if="shown.status === 'boundary'" class="boundary-bar">
            <span>严谨模式下未匹配受控语义模板或内置剧本。</span>
            <button
              type="button"
              class="boundary-reask"
              :disabled="!!chatThread.pending || !!chatThread.pause"
              @click="reaskInExplore"
            >
              用探索模式重问
            </button>
          </div>

          <ResultView
            :result="shown"
            :view="activeNode?.view ?? previewView"
            :favorite="Boolean(activeNode?.favorite)"
            :can-favorite="Boolean(activeNode)"
            :date="turnDate"
            @update-view="onUpdateView"
            @toggle-favorite="chatThread.toggleFavorite()"
            @use-sample="askQuestion(questions[0].text)"
            @datum-click="onDatumClick"
          />

          <EvidencePanel :result="shown" :mock-enabled="store.mockEnabled" />
        </article>

        <div v-else class="welcome">
          <div class="speaker"><Icon name="chat" :size="17" />沪电助手</div>
          <p>想了解哪个区域的充电情况？</p>
          <small>{{
            store.mockEnabled
              ? '可以查全市趋势、区域排名、充电桩总数和网格负荷。'
              : '可以指定区、街道、网格和时间，再接着上一轮提问或从历史节点分叉。'
          }}</small>
        </div>
      </div>

      <DataThread
        :nodes="sessionThread"
        :active-id="chatThread.activeId"
        :disabled="!!chatThread.pending"
        @open="openTurn"
        @fork="forkTurn"
      />

      <div class="input-area dialogue">
        <AgentPausePanel
          v-if="chatThread.pause"
          :pause="chatThread.pause"
          :busy="!!chatThread.pending"
          @resume="onResume"
          @cancel="chatThread.cancelPause()"
        />

        <div v-if="chatThread.error" class="notice" role="alert">
          {{ chatThread.error }}
          <button type="button" @click="retryFailed">重试</button>
        </div>

        <div
          v-if="sessionThread.length && !chatThread.pending && !chatThread.pause"
          class="follow"
          aria-label="继续追问"
        >
          <button v-for="item in suggestions" :key="item" type="button" @click="askQuestion(item)">
            {{ item }}
          </button>
        </div>

        <div class="questions">
          <button
            v-for="item in questions"
            :key="item.icon"
            type="button"
            :title="item.text"
            :disabled="!!chatThread.pending || !!chatThread.pause"
            @click="askQuestion(item.text)"
          >
            <Icon :name="item.icon" :size="15" />{{ item.label }}
          </button>
        </div>

        <div class="playbook-chips" aria-label="专题分析剧本">
          <button
            v-for="pb in playbooks"
            :key="pb.key"
            type="button"
            :title="pb.text"
            :disabled="!!chatThread.pending || !!chatThread.pause"
            @click="askQuestion(pb.text)"
          >
            <Icon :name="pb.icon" :size="14" />{{ pb.label }}
          </button>
        </div>

        <form class="composer" :class="{ paused: !!chatThread.pause }" @submit.prevent="askQuestion(draft)">
          <textarea
            ref="editor"
            v-model="draft"
            :readonly="!!chatThread.pending"
            :disabled="!!chatThread.pause"
            rows="2"
            maxlength="500"
            aria-label="输入问题"
            :placeholder="
              chatThread.pause
                ? '请先完成上方的澄清确认…'
                : activeNode
                  ? '继续追问或基于当前节点深入分析…'
                  : '例如，日充电量最高的五个区是哪些？'
            "
            @keydown="handleKey"
          />
          <div class="row">
            <label class="date">
              <Icon name="calendar" :size="15" />
              <select
                v-model="selectedDate"
                aria-label="查询日期"
                :disabled="!!chatThread.pending || !!chatThread.pause"
              >
                <option v-for="n in 7" :key="n">{{ '2026-09-0' + (8 - n) }}</option>
              </select>
            </label>
            <small>Enter 发送 · Shift + Enter 换行</small>
            <button
              class="send"
              :disabled="!!chatThread.pending || !!chatThread.pause || !draft.trim()"
              aria-label="发送问题"
            >
              <Icon name="send" :size="17" />
            </button>
          </div>
        </form>
        <small v-if="chatThread.storageWarning" class="notice">{{ chatThread.storageWarning }}</small>
      </div>
    </section>

    <div v-if="drawer" class="overlay" @click.self="drawer = null">
      <section role="dialog" aria-label="问答记录">
        <div class="row">
          <h2>{{ drawer === 'all' ? '历史记录' : '收藏夹' }}</h2>
          <button type="button" aria-label="关闭记录" @click="drawer = null">
            <Icon name="close" />
          </button>
        </div>
        <p v-if="!historyItems.length">
          {{ drawer === 'all' ? '暂无问答记录' : '收藏的回答会显示在这里' }}
        </p>
        <button
          v-for="turn in historyItems"
          :key="turn.id"
          type="button"
          class="record"
          :disabled="!!chatThread.pending"
          @click="openTurn(turn.id)"
        >
          <small>{{ turn.date }} · {{ turn.time }} {{ turn.favorite ? '· 已收藏' : '' }}</small>
          <span>{{ turn.question }}</span>
        </button>
      </section>
    </div>
  </main>
</template>

<style scoped src="./chat.css"></style>
