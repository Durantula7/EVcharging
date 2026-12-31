<script setup lang="ts">
import { computed, nextTick, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import type { Card, Overview } from '@/api/models';
import { formatMeasure } from './charting/format';
import { isRatioUnit } from './charting/compat';
import { useAsyncResource } from '@/composables/useAsyncResource';
import { useDismissible } from '@/composables/useDismissible';
import {
  displayOutputs,
  projectOutput,
  selectedOutput,
  useChatThreadStore,
  type TurnNode,
} from '@/stores/chatThread';
import { destination, selectedLocation, useDashboardStore } from '@/stores/dashboard';
import Icon from '@/components/layout/Icon.vue';
import StateView from '@/components/ui/StateView.vue';
import { humanizeClockText } from './charting/clockFormat';
import { dataNotice } from './evidence';
import type { ChartViewConfig } from './charting/transform';
import AgentPausePanel from './components/AgentPausePanel.vue';
import AgentTimelineTurn from './components/AgentTimelineTurn.vue';
import type { DatumClickPayload } from './components/ChartCanvas.vue';
import ResultWorkbench, {
  type MapOverridePayload,
  type WorkbenchTurn,
} from './components/ResultWorkbench.vue';
import StageProgress from './components/StageProgress.vue';
import OutputSummary from './components/OutputSummary.vue';
import { topicQuestions, questions } from './questions';

type PopoverKind = 'sessions' | 'overview' | 'prompts' | null;

const route = useRoute();
const router = useRouter();
const store = useDashboardStore();
const chatThread = useChatThreadStore();

const draft = ref('');
const drawerOpen = ref(false);
const activePopover = ref<PopoverKind>(null);
const mobileTab = ref<'timeline' | 'workbench'>('timeline');
const editor = ref<HTMLTextAreaElement>();
const timelineScroll = ref<HTMLElement>();
const mapOverride = ref<MapOverridePayload | null>(null);

const sessionAnchorRef = ref<HTMLElement>();
const sessionTriggerRef = ref<HTMLButtonElement>();
const overviewAnchorRef = ref<HTMLElement>();
const overviewTriggerRef = ref<HTMLButtonElement>();
const promptAnchorRef = ref<HTMLElement>();
const promptTriggerRef = ref<HTMLButtonElement>();
const lastPopoverTrigger = ref<HTMLElement>();

const drawerPanelRef = ref<HTMLElement>();
const drawerCloseBtnRef = ref<HTMLButtonElement>();
const favDrawerBtnRef = ref<HTMLButtonElement>();
const mobileTabRefs = ref<Array<HTMLButtonElement | null>>([]);

const stats: ReadonlyArray<readonly [string, string]> = [
  ['grid_count', '网格总数'],
  ['pile_count', '充电桩数'],
  ['energy_kwh', '日充电量'],
  ['load_ratio', '日均负载率'],
];

let disposed = false;
let latestScrollFrame: number | null = null;

chatThread.syncModeStorageIfNeeded();

watch(
  () => store.mockEnabled,
  (isMock) => {
    mapOverride.value = null;
    activePopover.value = null;
    chatThread.syncModeStorageIfNeeded();
    if (!isMock) {
      void chatThread.hydrateFromBackend({ force: true });
    }
  },
);

const sessionTurns = computed(() =>
  chatThread.sessionTurns.filter(turn => turn.id !== chatThread.pause?.turnId || turn.interrupted || turn.result.outputs.length),
);
const focusedTurn = computed(() => chatThread.activeTurn);
const evidenceTurn = computed(() => focusedTurn.value?.result.outputs?.length
  ? focusedTurn.value : chatThread.activeVisualTurn);
const results = computed(() => chatThread.pending?.outputs.length
  ? chatThread.pending.outputs : displayOutputs(evidenceTurn.value));
const shownOutput = computed(() => {
  if (!chatThread.pending?.outputs.length) return selectedOutput(evidenceTurn.value);
  return results.value.find((o) => o.result_id === chatThread.pending?.selectedOutputId) ?? results.value[0];
});
const visualTurn = computed(() => {
  const output = shownOutput.value;
  const p = chatThread.pending;
  if (p?.outputs.length && output) {
    return {
      id: 'stream', session: chatThread.session, time: '', favorite: false,
      question: p.question, date: chatThread.date,
      result: output,
    };
  }
  return evidenceTurn.value ? projectOutput(evidenceTurn.value, output) : null;
});
function chooseOutput(id: string) {
  chatThread.selectOutput(visualTurn.value?.id ?? chatThread.activeId, id);
  mapOverride.value = null;
}
const isFallbackVisual = computed(() =>
  !chatThread.pending?.outputs.length && evidenceTurn.value?.id !== focusedTurn.value?.id,
);
const sessions = computed(() => chatThread.sessions);

const currentSessionSummary = computed(
  () => sessions.value.find((s) => s.id === chatThread.session) ?? null,
);

const currentSessionTitle = computed(() => {
  if (currentSessionSummary.value?.title) return currentSessionSummary.value.title;
  return sessionTurns.value[0]?.question || '新对话';
});

const turnDate = computed(
  () => visualTurn.value?.date || focusedTurn.value?.date || chatThread.date,
);

const hasPendingPartialVisual = computed(() => Boolean(chatThread.pending?.outputs.length));
const followUpSuggestions = computed(() => focusedTurn.value?.result.follow_up_questions?.slice(0, 2) ?? []);

const favoriteItems = computed<TurnNode[]>(() => {
  return chatThread.order
    .map((id) => chatThread.nodes[id])
    .filter((n): n is TurnNode => Boolean(n && n.favorite))
    .reverse();
});

watch(
  [() => chatThread.activeId, () => visualTurn.value?.id, () => shownOutput.value?.result_id],
  () => {
    mapOverride.value = null;
  },
);

const pageActive = ref(true);

const {
  data: overviewData,
  pending: overviewPending,
  error: overviewFetchError,
  retry: retryOverview,
} = useAsyncResource<Overview>(
  () => ({
    path: '/history/overview',
    params: { date: turnDate.value, slot: 0 },
  }),
  { keepPrevious: false, enabled: pageActive },
);

const summary = computed<Record<string, Card>>(() => {
  const kpis = overviewData.value?.kpis;
  if (!kpis?.length) return {};
  return Object.fromEntries(kpis.map((item) => [item.key, item]));
});

const overviewError = computed(() => (overviewFetchError.value ? '全市指标暂不可用' : ''));

const activePopoverOpen = computed(() => activePopover.value !== null);
const activePopoverContainer = computed(() => {
  if (activePopover.value === 'sessions') return sessionAnchorRef.value;
  if (activePopover.value === 'overview') return overviewAnchorRef.value;
  if (activePopover.value === 'prompts') return promptAnchorRef.value;
  return undefined;
});

useDismissible({
  open: activePopoverOpen,
  container: activePopoverContainer,
  ignore: [sessionAnchorRef, overviewAnchorRef, promptAnchorRef],
  onDismiss: () => {
    activePopover.value = null;
  },
  restoreFocusTo: lastPopoverTrigger,
});

useDismissible({
  open: drawerOpen,
  container: drawerPanelRef,
  onDismiss: () => {
    drawerOpen.value = false;
  },
  restoreFocusTo: favDrawerBtnRef,
});

watch(drawerOpen, (open) => {
  if (open) {
    nextTick(() => {
      drawerCloseBtnRef.value?.focus();
    });
  }
});

function applyTimelineBottom() {
  const el = timelineScroll.value;
  if (!el) return;
  el.scrollTop = el.scrollHeight;
  // Tall tables should not push the beginning of the latest reply off screen.
  if (!chatThread.error && !chatThread.pause) {
    const answer = el.querySelector(chatThread.pending
      ? '.streaming-answer-card' : '.timeline-turn.latest .output-row');
    if (answer) {
      const offset = answer.getBoundingClientRect().top - el.getBoundingClientRect().top;
      if (offset < 0) el.scrollTop += offset - 12;
    }
  }
}

function scrollTimelineToBottom() {
  nextTick(() => {
    if (disposed) return;
    applyTimelineBottom();
    // KeepAlive re-insertion and async chart/table layout can still settle after nextTick.
    if (typeof requestAnimationFrame === 'function') {
      if (latestScrollFrame !== null && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(latestScrollFrame);
      }
      latestScrollFrame = requestAnimationFrame(() => {
        latestScrollFrame = null;
        if (!disposed) applyTimelineBottom();
      });
    }
  });
}

watch(
  [
    () => chatThread.session,
    () => sessionTurns.value.length,
    () => sessionTurns.value[sessionTurns.value.length - 1]?.id ?? '',
    () => chatThread.pending?.progress.length ?? 0,
    () => chatThread.pending?.outputs.length ?? 0,
    () => Boolean(chatThread.pending),
    () => Boolean(chatThread.pause),
    () => chatThread.error,
  ],
  () => {
    scrollTimelineToBottom();
  },
  { flush: 'post' },
);

watch(mobileTab, (tab) => {
  if (tab === 'timeline') scrollTimelineToBottom();
}, { flush: 'post' });

function togglePopover(kind: Exclude<PopoverKind, null>) {
  if (activePopover.value === kind) {
    activePopover.value = null;
    return;
  }
  lastPopoverTrigger.value =
    kind === 'sessions'
      ? sessionTriggerRef.value
      : kind === 'overview'
        ? overviewTriggerRef.value
        : promptTriggerRef.value;
  activePopover.value = kind;
}

function closeOverlays() {
  activePopover.value = null;
  drawerOpen.value = false;
}

function setMobileTabRef(index: number, el: unknown) {
  mobileTabRefs.value[index] = el instanceof HTMLButtonElement ? el : null;
}

function onMobileTabKeydown(index: number, e: KeyboardEvent) {
  if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight' && e.key !== 'Home' && e.key !== 'End') {
    return;
  }
  e.preventDefault();
  const nextIndex = e.key === 'Home' ? 0 : e.key === 'End' ? 1 : (index + 1) % 2;
  mobileTab.value = nextIndex === 0 ? 'timeline' : 'workbench';
  mobileTabRefs.value[nextIndex]?.focus();
}

onMounted(() => {
  if (!store.mockEnabled) {
    void chatThread.hydrateFromBackend().finally(() => {
      if (!disposed) scrollTimelineToBottom();
    });
  }
  scrollTimelineToBottom();
});

onActivated(() => {
  pageActive.value = true;
  // KeepAlive detaches the page while on other routes; browsers reset the detached scroller.
  scrollTimelineToBottom();
});

onDeactivated(() => {
  pageActive.value = false;
  closeOverlays();
});

onUnmounted(() => {
  disposed = true;
  if (latestScrollFrame !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(latestScrollFrame);
    latestScrollFrame = null;
  }
});

function startOver() {
  if (chatThread.pending) return;
  mapOverride.value = null;
  draft.value = '';
  closeOverlays();
  chatThread.startOver();
  mobileTab.value = 'timeline';
  nextTick(() => editor.value?.focus());
}

function copyArchivedQuestion() {
  const original = focusedTurn.value?.question;
  startOver();
  draft.value = original ?? '';
}

function referenceOutput() {
  const turn = evidenceTurn.value;
  const output = shownOutput.value;
  if (!turn || !output) return;
  chatThread.referenceResult(turn.id, output.result_id);
  mobileTab.value = 'timeline';
  nextTick(() => editor.value?.focus());
}

function onSelectTurn(turnId: string) {
  if (chatThread.pending) return;
  mapOverride.value = null;
  activePopover.value = null;
  chatThread.focusTurn(turnId);
  const picked = chatThread.nodes[turnId];
  if (picked?.result.outputs.length) {
    mobileTab.value = 'workbench';
  }
}

async function onSwitchSession(sessionId: string) {
  if (chatThread.pending) return;
  mapOverride.value = null;
  activePopover.value = null;
  await chatThread.switchSession(sessionId);
  if (!disposed) scrollTimelineToBottom();
}

async function onDeleteSession(sessionId: string) {
  if (chatThread.pending) return;
  mapOverride.value = null;
  await chatThread.deleteSession(sessionId);
}

function openFavoriteTurn(turnId: string) {
  if (chatThread.pending) return;
  mapOverride.value = null;
  drawerOpen.value = false;
  chatThread.focusTurn(turnId);
  scrollTimelineToBottom();
}

async function askQuestion(text: string) {
  const q = text.trim();
  if (!q || chatThread.pending || chatThread.pause || chatThread.archived || chatThread.deleting.has(chatThread.session)) return;
  mapOverride.value = null;
  closeOverlays();
  const originalDraft = draft.value;
  const session = chatThread.session;
  draft.value = '';
  mobileTab.value = 'timeline';
  scrollTimelineToBottom();
  const res = await chatThread.ask(q);
  if (!disposed && !res && chatThread.error && session === chatThread.session && !draft.value) {
    draft.value = originalDraft || q;
  }
  if (!disposed) {
    scrollTimelineToBottom();
  }
}

async function onResume(choice: { choiceId?: string; text?: string }) {
  mapOverride.value = null;
  const session = chatThread.session;
  const result = await chatThread.resume(choice);
  if (!result && choice.text && !chatThread.pause && chatThread.session === session) draft.value = choice.text;
  if (!disposed) scrollTimelineToBottom();
}

async function retryFailed() {
  const res = await chatThread.retryFailed();
  if (!disposed && res) {
    draft.value = '';
  }
}

function onUpdateView(patch: Partial<ChartViewConfig>) {
  const target = visualTurn.value;
  if (!target) return;
  chatThread.updateTurnView(target.id, patch);
}

function onToggleFavorite(turnId: string) {
  chatThread.toggleFavorite(turnId);
}

function onChartPointSelect(payload: DatumClickPayload) {
  mapOverride.value = payload;
}

function onJumpDashboard(turn: WorkbenchTurn) {
  if (!turn.result.link) return;
  const target = selectedLocation(turn.result.link, mapOverride.value);
  void router.push(destination({ ...target, date: target.date ?? turn.date ?? chatThread.date }));
}

function handleKey(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    void askQuestion(draft.value);
  }
}

watch(
  () => [route.query.date, route.query.q] as const,
  ([rawDate, rawQ]) => {
    if (route.name !== 'chat') return;
    let shouldReplace = false;
    if (typeof rawDate === 'string' && /^2026-09-0[1-7]$/.test(rawDate.trim())) {
      chatThread.date = rawDate.trim();
      shouldReplace = true;
    }
    if (typeof rawQ === 'string' && rawQ.trim()) {
      if (chatThread.archived) startOver();
      void askQuestion(rawQ);
      shouldReplace = true;
    }
    if (shouldReplace) {
      const {q, date, ...rest} = route.query;
      void router.replace({ path: '/chat', query: rest });
    }
  },
  { immediate: true },
);
</script>

<template>
  <main
    id="main-content"
    tabindex="-1"
    class="chat-workspace p2-current"
    aria-label="智能问数工作台"
  >
    <!-- 42px Translucent Apple Sub-header -->
    <header class="chat-subheader">
      <div class="sub-left">
        <RouterLink
          :to="'/' + store.lastPage"
          class="sub-link"
          title="返回监控大屏"
          aria-label="返回大屏"
        >
          <Icon name="back" :size="14" class="sub-ic" />
          <span>返回大屏</span>
        </RouterLink>
        <button
          type="button"
          class="sub-btn new-chat-btn"
          title="新对话"
          aria-label="新对话"
          :disabled="!!chatThread.pending"
          @click="startOver"
        >
          <Icon name="new" :size="14" class="sub-ic" />
          <span>新对话</span>
        </button>
      </div>

      <div class="sub-center">
        <!-- Session Switcher Popover -->
        <div ref="sessionAnchorRef" class="popover-anchor" data-popover-root>
          <button
            ref="sessionTriggerRef"
            type="button"
            class="sub-pill session-trigger"
            :class="{ open: activePopover === 'sessions' }"
            :aria-expanded="activePopover === 'sessions'"
            data-testid="session-switcher"
            @click="togglePopover('sessions')"
          >
            <Icon name="history" :size="13" class="sub-ic" />
            <span class="session-prefix">会话:</span>
            <span class="session-label">{{ currentSessionTitle }}</span>
            <small v-if="sessionTurns.length" class="pill-count">{{ sessionTurns.length }}</small>
            <span class="caret" aria-hidden="true">▾</span>
          </button>

          <Transition name="apple-pop">
            <section
              v-if="activePopover === 'sessions'"
              class="popover-panel session-popover"
              role="dialog"
              aria-label="历史会话列表"
            >
              <div class="popover-head">
                <strong>历史会话</strong>
                <button
                  type="button"
                  class="popover-action"
                  :disabled="!!chatThread.pending"
                  @click="startOver"
                >
                  + 新对话
                </button>
              </div>
              <div v-if="sessions.length" class="session-list">
                <div
                  v-for="s in sessions"
                  :key="s.id"
                  class="session-row"
                  :class="{ current: s.id === chatThread.session }"
                >
                  <button
                    type="button"
                    class="session-pick"
                    :disabled="!!chatThread.pending || chatThread.deleting.has(s.id)"
                    @click="onSwitchSession(s.id)"
                  >
                    <span class="session-pick-title">{{ s.title }}</span>
                    <small class="session-pick-meta">
                      {{ s.archived ? '归档 · ' : '' }}{{ s.date }} · {{ s.turnCount }} 轮{{ s.lastTime ? ` · ${s.lastTime}` : '' }}
                    </small>
                  </button>
                  <button
                    type="button"
                    class="session-del"
                    :disabled="!!chatThread.pending || chatThread.deleting.has(s.id)"
                    aria-label="删除会话"
                    title="删除此会话"
                    @click.stop="onDeleteSession(s.id)"
                  >
                    <Icon name="close" :size="13" />
                  </button>
                </div>
              </div>
              <p v-else class="popover-empty">暂无历史会话记录</p>
            </section>
          </Transition>
        </div>

        <!-- Expandable Citywide Overview Pill Popover -->
        <div ref="overviewAnchorRef" class="popover-anchor" data-popover-root>
          <button
            ref="overviewTriggerRef"
            type="button"
            class="sub-pill overview-trigger"
            :class="{ open: activePopover === 'overview' }"
            :aria-expanded="activePopover === 'overview'"
            data-testid="overview-pill"
            @click="togglePopover('overview')"
          >
            <Icon name="city" :size="13" class="sub-ic" />
            <span>全市概览</span>
            <span class="caret" aria-hidden="true">▾</span>
          </button>

          <Transition name="apple-pop">
            <section
              v-if="activePopover === 'overview'"
              class="popover-panel overview-popover"
              role="dialog"
              aria-label="全市概览指标"
            >
              <div class="popover-head">
                <strong>全市运行概览</strong>
                <small>{{ overviewError || (overviewPending ? '加载中…' : turnDate) }}</small>
              </div>
              <StateView
                v-if="overviewError"
                state="error"
                compact
                :message="overviewError"
                class="overview-state"
                @retry="retryOverview"
              />
              <dl class="overview-kpis" :class="{ loading: overviewPending }">
                <div v-for="[key, label] in stats" :key="key" :title="summary[key]?.formula">
                  <dt>{{ label }}</dt>
                  <dd>
                    {{ formatMeasure(summary[key]?.value, summary[key]?.unit, 0) }}
                    <small v-if="summary[key]?.unit && !isRatioUnit(summary[key].unit)">
                      {{ summary[key].unit }}
                    </small>
                  </dd>
                </div>
              </dl>
            </section>
          </Transition>
        </div>
      </div>

      <div class="sub-right">
        <span class="sub-date-display" title="当前展示数据日期">
          <Icon name="calendar" :size="13" class="sub-ic" />
          <span>{{ turnDate }}</span>
        </span>

        <button
          ref="favDrawerBtnRef"
          type="button"
          class="sub-btn fav-drawer-btn"
          aria-label="收藏夹"
          :aria-expanded="drawerOpen"
          @click="drawerOpen = true; activePopover = null"
        >
          <Icon name="star" :size="13" class="sub-ic" />
          <span>收藏夹</span>
          <small v-if="favoriteItems.length" class="pill-count">{{ favoriteItems.length }}</small>
        </button>
      </div>
    </header>

    <!-- Compact Mobile Pane Switcher (< 1024px only) -->
    <div class="mobile-switcher" role="tablist" aria-label="视图切换">
      <button
        :ref="(el) => setMobileTabRef(0, el)"
        type="button"
        role="tab"
        :class="{ active: mobileTab === 'timeline' }"
        :aria-selected="mobileTab === 'timeline'"
        :tabindex="mobileTab === 'timeline' ? 0 : -1"
        @click="mobileTab = 'timeline'"
        @keydown="onMobileTabKeydown(0, $event)"
      >
        对话与记录
        <small v-if="sessionTurns.length">({{ sessionTurns.length }})</small>
      </button>
      <button
        :ref="(el) => setMobileTabRef(1, el)"
        type="button"
        role="tab"
        :class="{ active: mobileTab === 'workbench' }"
        :aria-selected="mobileTab === 'workbench'"
        :tabindex="mobileTab === 'workbench' ? 0 : -1"
        @click="mobileTab = 'workbench'"
        @keydown="onMobileTabKeydown(1, $event)"
      >
        图表与证据
      </button>
    </div>

    <!-- Main Dual-Column Workspace (34% Left Rail / 66% Right Workbench) -->
    <div class="chat-columns" :data-mobile-tab="mobileTab">
      <!-- Left Column: Conversation & Agent Reasoning Timeline -->
      <section class="timeline-pane" aria-label="对话与执行记录">
        <div ref="timelineScroll" class="timeline-scroll" aria-live="polite">
          <div
            v-if="!sessionTurns.length && !chatThread.pending && !chatThread.pause"
            class="timeline-empty"
          >
            <div class="day-guide">
              <h2>从一条街道的负荷看起</h2>
              <p>9 月 7 日，杨浦区长海路街道 · 96 时段示意</p>
              <div class="day-slots" aria-label="全天 96 个时段，17 至 20 点为故障窗口">
                <i v-for="n in 96" :key="n" :class="{ fault: n >= 69 && n <= 80 }" />
              </div>
              <div class="day-hours"><span>00:00</span><span>12:00</span><span>17–20 时故障窗口</span><span>24:00</span></div>
              <button type="button" class="start-curve" @click="askQuestion('看长海路街道 9 月 7 日全天负荷')">
                <Icon name="realtime" :size="16" /> 查询全天负荷曲线
              </button>
              <p>再问最新负荷比前五天同期怎样，下一时段有没有过载风险。</p>
            </div>
          </div>

          <div v-else class="timeline-feed">
            <AgentTimelineTurn
              v-for="(turn, idx) in sessionTurns"
              :key="turn.id"
              :turn="turn"
              :is-active="turn.id === chatThread.activeId"
              :is-latest="idx === sessionTurns.length - 1 && !chatThread.pending"
              :disabled="!!chatThread.pending"
              @select="onSelectTurn"
              @toggle-favorite="onToggleFavorite"
              @pick="(id, key) => { onSelectTurn(id); chooseOutput(key) }"
            />
          </div>

          <StageProgress
            v-if="chatThread.pending"
            :progress="chatThread.pending.progress"
            :live="true"
            :question="chatThread.pending.question"
            @cancel="chatThread.abortPending()"
          />

          <section
            v-if="hasPendingPartialVisual"
            class="streaming-answer-card"
            role="status"
            aria-live="polite"
            data-testid="verified-answer"
          >
            <div class="streaming-answer-head">
              <span class="streaming-speaker">
                <Icon name="chat" :size="13" />
                <span>沪电助手</span>
              </span>
              <span class="streaming-badge">{{ dataNotice(results) || '已核验' }} · {{ results.length }} 项</span>
            </div>
            <p v-for="item in results" :key="item.result_id" class="streaming-answer-body">
              {{ humanizeClockText(item.answer) }}
            </p>
          </section>

          <AgentPausePanel
            v-if="chatThread.pause"
            :pause="chatThread.pause"
            :busy="!!chatThread.pending || chatThread.pause.cancelling"
            @resume="onResume"
            @cancel="chatThread.cancelPause()"
          />

          <p v-if="chatThread.stopped" class="timeline-notice" role="status">已停止本次查询，可继续提问。</p>
          <div v-if="chatThread.error" class="timeline-notice" role="alert">
            <span>{{ chatThread.error }}</span>
            <button v-if="chatThread.failedQuestion" type="button" @click="retryFailed">
              重试
            </button>
          </div>
        </div>

        <!-- Floating Bottom Composer Dock -->
        <div v-if="chatThread.archived" class="composer-dock">
          <div class="context-note">
            <span>历史会话仅供查看</span>
            <button type="button" @click="copyArchivedQuestion">复制问题并新建会话</button>
          </div>
        </div>
        <div v-else class="composer-dock">
          <div v-if="chatThread.focus" class="context-note" role="status">
            <span :title="chatThread.focusTitle">引用 · {{ chatThread.focusTitle }}</span>
            <button type="button" @click="chatThread.focus = null">取消引用</button>
          </div>
          <div
            v-if="followUpSuggestions.length && !chatThread.pending && !chatThread.pause"
            class="follow-strip"
            aria-label="推荐追问"
          >
            <button
              v-for="item in followUpSuggestions"
              :key="item"
              type="button"
              class="follow-chip"
              :title="item"
              @click="askQuestion(item)"
            >
              {{ item }}
            </button>
          </div>

          <form
            class="composer"
            :class="{ paused: !!chatThread.pause }"
            @submit.prevent="askQuestion(draft)"
          >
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
                  : sessionTurns.length
                    ? '继续追问或发起新的分析问题…'
                    : '输入分析问题，例如：浦东新区充电量前 5 街道？'
              "
              @keydown="handleKey"
            />

            <div class="composer-foot">
              <div ref="promptAnchorRef" class="popover-anchor" data-popover-root>
                <button
                  ref="promptTriggerRef"
                  type="button"
                  class="prompt-menu-btn"
                  :class="{ open: activePopover === 'prompts' }"
                  :disabled="!!chatThread.pending || !!chatThread.pause"
                  :aria-expanded="activePopover === 'prompts'"
                  aria-label="常用问法与专题分析"
                  title="常用问法与专题分析"
                  data-testid="prompt-menu-btn"
                  @click="togglePopover('prompts')"
                >
                  <Icon name="new" :size="15" />
                </button>

                <Transition name="apple-pop">
                  <section
                    v-if="activePopover === 'prompts'"
                    class="popover-panel prompt-popover"
                    role="dialog"
                    aria-label="常用问法与专题分析"
                  >
                    <div class="prompt-group">
                      <h6>精选示例</h6>
                      <button
                        v-for="item in questions"
                        :key="item.text"
                        type="button"
                        class="prompt-item"
                        @click="askQuestion(item.text)"
                      >
                        <Icon :name="item.icon" :size="14" class="prompt-ic teal" />
                        <span class="prompt-item-copy">
                          <b>{{ item.label }}</b>
                          <small>{{ item.text }}</small>
                        </span>
                      </button>
                    </div>

                    <div class="prompt-group">
                      <h6>专题分析</h6>
                      <button
                        v-for="topic in topicQuestions"
                        :key="topic.key"
                        type="button"
                        class="prompt-item"
                        @click="askQuestion(topic.text)"
                      >
                        <Icon :name="topic.icon" :size="14" class="prompt-ic amber" />
                        <span class="prompt-item-copy">
                          <b>{{ topic.label }}</b>
                          <small>{{ topic.text }}</small>
                        </span>
                      </button>
                    </div>
                  </section>
                </Transition>
              </div>

              <span class="composer-hint">Enter 发送</span>

              <button
                type="submit"
                class="send-btn"
                :disabled="!!chatThread.pending || !!chatThread.pause || !draft.trim()"
                aria-label="发送问题"
              >
                <Icon name="send" :size="15" />
              </button>
            </div>
          </form>

          <small v-if="chatThread.storageWarning" class="storage-warn">
            {{ chatThread.storageWarning }}
          </small>
        </div>
      </section>

      <!-- Right Column: Visualization & Evidence Workbench -->
      <section class="workbench-pane" aria-label="可视化与证据结果区">
        <OutputSummary
          v-if="shownOutput"
          :outputs="results"
          :selected="shownOutput"
          :busy="hasPendingPartialVisual"
          :can-reference="!chatThread.archived && !chatThread.pending && !chatThread.pause"
          @reference="referenceOutput"
          @select="chooseOutput"
        />
        <ResultWorkbench
          :key="(visualTurn?.id || '') + (shownOutput?.result_id || '')"
          :visual-turn="visualTurn"
          :archived="chatThread.archived"
          :is-fallback-visual="isFallbackVisual"
          :is-streaming="!!chatThread.pending"
          :overview="summary"
          :overview-pending="overviewPending"
          :overview-error="overviewError"
          :date="turnDate"
          :is-favorite="Boolean(visualTurn?.favorite)"
          :map-override="mapOverride"
          :mock-enabled="store.mockEnabled"
          @ask="askQuestion"
          @update-view="onUpdateView"
          @toggle-favorite="onToggleFavorite"
          @jump-dashboard="onJumpDashboard"
          @chart-point-select="onChartPointSelect"
          @retry-overview="retryOverview"
        />
      </section>
    </div>

    <!-- Favorites Drawer -->
    <Transition name="drawer-slide">
      <div v-if="drawerOpen" class="drawer-overlay" @click.self="drawerOpen = false">
        <section
          ref="drawerPanelRef"
          class="favorites-drawer"
          role="dialog"
          aria-modal="true"
          aria-label="收藏夹"
        >
          <div class="drawer-head">
            <h2>收藏夹</h2>
            <button
              ref="drawerCloseBtnRef"
              type="button"
              class="drawer-close"
              aria-label="关闭收藏夹"
              @click="drawerOpen = false"
            >
              <Icon name="close" :size="15" />
            </button>
          </div>
          <p v-if="!favoriteItems.length" class="drawer-empty">
            收藏的分析结果会显示在这里，点击任意记录即可回到对应图表与证据。
          </p>
          <div v-else class="drawer-list">
            <div v-for="turn in favoriteItems" :key="turn.id" class="fav-record">
              <button
                type="button"
                class="fav-record-main"
                :disabled="!!chatThread.pending"
                @click="openFavoriteTurn(turn.id)"
              >
                <small>{{ turn.date }} · {{ turn.time }}</small>
                <span>{{ turn.question }}</span>
              </button>
              <button
                type="button"
                class="fav-unstar"
                :disabled="turn.result.archived"
                aria-label="取消收藏"
                title="取消收藏"
                @click="onToggleFavorite(turn.id)"
              >
                <Icon name="star" :size="14" />
              </button>
            </div>
          </div>
        </section>
      </div>
    </Transition>
  </main>
</template>

<style scoped src="./chat.css"></style>
