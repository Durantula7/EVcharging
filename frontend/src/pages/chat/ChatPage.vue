<script setup lang="ts">
import { computed, ref, onUnmounted, nextTick, watch } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { useDashboardStore, destination } from '@/stores/dashboard';
import { request } from '@/api/request';
import { format, type Answer, type Card, type Overview } from '@/api/models';
import QuestionMap from '@/components/map/QuestionMap.vue';
import Icon from '@/components/layout/Icon.vue';
import AnswerChart from './AnswerChart.vue';
import { questions } from './questions';
type Turn = {
  id: string;
  session: string;
  question: string;
  result: Answer;
  date: string;
  favorite: boolean;
  time: string;
};
const route = useRoute(),
  router = useRouter(),
  store = useDashboardStore();
const key = 'evcharging.chat.' + (store.mockEnabled ? 'demo' : 'api');
const uuid = () => crypto.randomUUID?.() ?? 'q-' + Date.now() + Math.random();
const turns = ref<Turn[]>([]);
const session = ref<string>(uuid()),
  active = ref(''),
  draft = ref(''),
  error = ref(''),
  pending = ref('');
const drawer = ref<'all' | 'saved' | null>(null);
const editor = ref<HTMLTextAreaElement>(),
  messages = ref<HTMLElement>();
const date = ref(store.date);
const failed = ref('');
const warning = ref('');
let disposed = false;
try {
  const saved = JSON.parse(localStorage.getItem(key) || 'null');
  if (Array.isArray(saved?.turns)) {
    turns.value = saved.turns.filter((t: Turn) => t?.result && t?.question);
    if (!route.query.q) {
      session.value = saved.session || session.value;
      active.value = saved.active || '';
      date.value = saved.date || date.value;
    }
  }
} catch {}
const thread = computed(() => turns.value.filter((t) => t.session === session.value));
const picked = computed(() => thread.value.find((t) => t.id === active.value) || thread.value.at(-1));
const answer = computed(() => picked.value?.result);
const preview = ref<Answer>();
const previewBusy = ref(false);
const reviewing = computed(() => !pending.value && !picked.value && !!preview.value);
const shown = computed(() => answer.value || preview.value);
const sqlText = computed(() => {
  const traces = shown.value?.trace || [];
  return [...new Set([shown.value?.sql, ...traces.map((t) => t.sql)].filter((v): v is string => !!v))].join(
    '\n\n',
  );
});
const copyLabel = ref('复制 SQL');
const hasDetails = computed(
  () => !!(sqlText.value || shown.value?.plan?.length || shown.value?.trace?.length),
);
const steps = computed(() => shown.value?.trace || []);
const resultTitle = computed(() => picked.value?.question || (reviewing.value ? questions[0].text : ''));
const turnDate = computed(() => picked.value?.date || date.value);
const summary = ref<Record<string, Card>>({});
const stats = [
  ['grid_count', '网格总数'],
  ['pile_count', '充电桩数'],
  ['energy_kwh', '日充电量'],
  ['load_ratio', '日均负载率'],
];
const overviewError = ref('');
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
const resetTime = ref<number>();
async function copySql() {
  try {
    await navigator.clipboard.writeText(sqlText.value);
    copyLabel.value = '已复制';
  } catch {
    copyLabel.value = '请选中语句手动复制';
  }
  window.clearTimeout(resetTime.value);
  resetTime.value = window.setTimeout(() => (copyLabel.value = '复制 SQL'), 2400);
}
watch(shown, () => {
  copyLabel.value = '复制 SQL';
});
// Only the explicitly local, CSV-backed demo has a preview. Never submit to the real agent on page load.
watch(
  [date, picked, pending],
  async ([day, turn, busy], _, onCleanup) => {
    let cancelled = false;
    onCleanup(() => {
      cancelled = true;
    });
    preview.value = undefined;
    previewBusy.value = false;
    if (!store.mockEnabled || turn || busy || route.query.q || error.value) return;
    previewBusy.value = true;
    try {
      const reply = await request<Answer>('/chat/turn', {}, 'POST', {
        session_id: 'preview',
        message: questions[0].text,
        context: { date: day },
      });
      if (!cancelled) preview.value = reply.data;
    } catch {
      // Keep the normal empty state when this optional sample was not generated.
    } finally {
      if (!cancelled) previewBusy.value = false;
    }
  },
  { immediate: true },
);

const history = computed(() => turns.value.filter((t) => drawer.value === 'all' || t.favorite).reverse());
const suggestions = computed(() =>
  answer.value?.follow_up_questions?.length
    ? answer.value.follow_up_questions.slice(0, 3)
    : questions
        .filter((item) => item.text !== picked.value?.question)
        .slice(0, 2)
        .map((item) => item.text),
);
function persist() {
  try {
    const retained = turns.value.filter((t, i) => t.favorite || i >= turns.value.length - 30);
    localStorage.setItem(
      key,
      JSON.stringify({ turns: retained, active: active.value, session: session.value, date: date.value }),
    );
  } catch {
    warning.value = '当前浏览器无法保存记录';
  }
}
function startOver() {
  if (pending.value) return;
  session.value = uuid();
  active.value = '';
  error.value = '';
  failed.value = '';
  draft.value = '';
  drawer.value = null;
  persist();
  nextTick(() => editor.value?.focus());
}
function openTurn(t: Turn) {
  if (pending.value) return;
  const changed = t.session !== session.value;
  session.value = t.session;
  active.value = t.id;
  date.value = t.date;
  drawer.value = null;
  if (changed) {
    draft.value = '';
    error.value = '';
  }
  persist();
  scrollEnd();
}
function toggleFavorite() {
  if (picked.value) {
    picked.value.favorite = !picked.value.favorite;
    persist();
  }
}
function scrollEnd() {
  nextTick(() => {
    if (messages.value) messages.value.scrollTop = 0;
  });
}
async function ask(text: string) {
  const q = text.trim();
  const requestedDate = date.value;
  if (!q || pending.value) return;
  pending.value = q;
  failed.value = '';
  error.value = '';
  draft.value = '';
  drawer.value = null;
  scrollEnd();
  try {
    const previous = picked.value?.result.link;
    const context = {
      page: previous?.page || store.lastPage,
      date: requestedDate,
      slot: previous?.slot ?? store.slot,
      district: previous ? previous.focus : store.focusDistrict || undefined,
      street: previous ? previous.street : store.focusStreet || undefined,
      grid_id: previous ? previous.grid_id : store.selectedGridId || undefined,
      metric: previous?.metric || store.metric,
    };
    const { data } = await request<Answer>('/chat/turn', {}, 'POST', {
      session_id: session.value,
      message: q,
      context,
    });
    if (disposed) return;
    const id = uuid();
    turns.value.push({
      id,
      session: session.value,
      question: q,
      result: data,
      date: requestedDate,
      favorite: false,
      time: new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' }),
    });
    active.value = id;
    store.lastQuestion = q;
    persist();
  } catch (e) {
    if (!disposed) {
      failed.value = q;
      error.value = (e as Error).message;
      draft.value = q;
    }
  } finally {
    pending.value = '';
    scrollEnd();
  }
}
function handleKey(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    ask(draft.value);
  }
}
watch(
  () => route.query.q,
  (q) => {
    if (typeof q === 'string' && q.trim() && route.name === 'chat') {
      void ask(q);
      void router.replace({ path: '/chat' });
    }
  },
  { immediate: true },
);
onUnmounted(() => {
  disposed = true;
  window.clearTimeout(resetTime.value);
});
</script>
<template>
  <main class="chat" @keydown.esc="drawer = null">
    <section aria-label="查询地图" class="map-slot">
      <QuestionMap :date="turnDate" :link="shown?.link" />
    </section>
    <section class="workbench chat-stage" aria-label="智能问数">
      <div class="top-tools">
        <div>
          <RouterLink :to="'/' + store.lastPage" title="返回大屏"
            ><Icon name="back" :size="16" /><span>返回大屏</span></RouterLink
          >
          <button class="new" :disabled="!!pending" @click="startOver">
            <Icon name="new" :size="16" />新对话
          </button>
        </div>
        <h2>智能问数</h2>
        <div>
          <button aria-label="历史记录" @click="drawer = 'all'">
            <Icon name="history" :size="16" />历史记录
          </button>
          <button aria-label="收藏夹" @click="drawer = 'saved'"><Icon name="save" :size="16" />收藏夹</button>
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
        <div v-if="pending || previewBusy" class="loading" role="status">
          <p v-if="pending">{{ pending }}</p>
          <span>正在读取数据…</span>
        </div>
        <article v-else-if="shown" class="analysis" :key="picked?.id || date">
          <div class="question">
            <span>{{ resultTitle }}</span>
          </div>
          <div class="speaker">
            <Icon name="chat" :size="17" />沪电助手<small v-if="reviewing">本地示例</small
            ><time v-else>{{ picked?.time }}</time>
          </div>
          <p class="conclusion">{{ shown.answer }}</p>
          <AnswerChart :result="shown" />
          <div class="result-actions">
            <RouterLink v-if="shown.link" class="locate" :to="destination(shown.link)"
              ><Icon name="pin" :size="15" />定位到大屏</RouterLink
            >
            <button
              v-if="picked"
              :class="{ saved: picked.favorite }"
              :aria-pressed="picked.favorite"
              @click="toggleFavorite"
            >
              <Icon name="save" :size="15" />{{ picked.favorite ? '已收藏' : '收藏' }}
            </button>
            <button v-else @click="ask(questions[0].text)">
              <Icon name="forward" :size="15" />用此示例提问
            </button>
            <div class="sources" v-if="shown.sources?.length">
              <Icon name="database" :size="14" />
              <span v-for="(source, i) in shown.sources" :key="i">{{ source.name }} · {{ source.mode }}</span>
            </div>
          </div>
          <details class="execution">
            <summary>
              执行记录与 SQL
              <span>{{
                steps.length
                  ? steps.length + ' 步'
                  : hasDetails
                    ? '展开详情'
                    : store.mockEnabled
                      ? '本地查询'
                      : '无查询语句'
              }}</span>
            </summary>
            <p v-if="!hasDetails">
              {{ store.mockEnabled ? '查询使用本地 CSV 数据，未执行 SQL。' : '本次回答未返回执行记录。' }}
            </p>
            <p v-for="step in shown.plan" :key="step.step">{{ step.step }}. {{ step.summary }}</p>
            <div v-for="(step, i) in steps" :key="i">
              <b>{{ step.tool }}</b> · {{ step.summary }}
              <small v-if="step.elapsed_ms != null">{{ step.elapsed_ms }} ms</small>
            </div>
            <template v-if="sqlText">
              <pre>{{ sqlText }}</pre>
              <button class="copy" @click="copySql">{{ copyLabel }}</button>
            </template>
          </details>
        </article>
        <div v-else class="welcome">
          <div class="speaker"><Icon name="chat" :size="17" />沪电助手</div>
          <p>想了解哪个区域的充电情况？</p>
          <small>{{
            store.mockEnabled
              ? '可以查全市趋势、区域排名、充电桩总数和网格负荷。'
              : '可以指定区、街道、网格和时间，再接着上一轮提问。'
          }}</small>
        </div>
        <details class="conversation-log" v-if="thread.length">
          <summary>本次对话 · {{ thread.length }} 轮</summary>
          <div v-for="t in thread" :key="t.id" class="turn" :class="{ selected: t.id === picked?.id }">
            <button @click="openTurn(t)" :disabled="!!pending" :aria-pressed="t.id === picked?.id">
              <time>{{ t.time }}</time>
              <span>{{ t.question }}</span>
              <Icon name="arrow" :size="14" />
            </button>
          </div>
        </details>
      </div>
      <div class="input-area dialogue">
        <div v-if="error" class="notice" role="alert">
          {{ error }}<button @click="ask(failed)">重试</button>
        </div>
        <div v-if="thread.length && !pending" class="follow" aria-label="继续追问">
          <button v-for="item in suggestions" :key="item" @click="ask(item)">{{ item }}</button>
        </div>
        <div class="questions">
          <button
            v-for="item in questions"
            :key="item.icon"
            :title="item.text"
            :disabled="!!pending"
            @click="ask(item.text)"
          >
            <Icon :name="item.icon" :size="15" />{{ item.label }}
          </button>
        </div>
        <form class="composer" @submit.prevent="ask(draft)">
          <textarea
            ref="editor"
            v-model="draft"
            :readonly="!!pending"
            rows="2"
            maxlength="500"
            aria-label="输入问题"
            :placeholder="picked ? '继续追问…' : '例如，日充电量最高的五个区是哪些？'"
            @keydown="handleKey"
          />
          <div class="row">
            <label class="date">
              <Icon name="calendar" :size="15" />
              <select v-model="date" aria-label="查询日期" :disabled="!!pending" @change="persist">
                <option v-for="n in 7" :key="n">{{ '2026-09-0' + (8 - n) }}</option>
              </select>
            </label>
            <small>Enter 发送 · Shift + Enter 换行</small>
            <button class="send" :disabled="!!pending || !draft.trim()" aria-label="发送问题">
              <Icon name="send" :size="17" />
            </button>
          </div>
        </form>
        <small v-if="warning" class="notice">{{ warning }}</small>
      </div>
    </section>
    <div v-if="drawer" class="overlay" @click.self="drawer = null">
      <section role="dialog" aria-label="问答记录">
        <div class="row">
          <h2>{{ drawer === 'all' ? '历史记录' : '收藏夹' }}</h2>
          <button aria-label="关闭记录" @click="drawer = null"><Icon name="close" /></button>
        </div>
        <p v-if="!history.length">{{ drawer === 'all' ? '暂无问答记录' : '收藏的回答会显示在这里' }}</p>
        <button
          class="record"
          v-for="turn in history"
          :key="turn.id"
          @click="openTurn(turn)"
          :disabled="!!pending"
        >
          <small>{{ turn.date }} · {{ turn.time }} {{ turn.favorite ? '· 已收藏' : '' }}</small>
          <span>{{ turn.question }}</span>
        </button>
      </section>
    </div>
  </main>
</template>
<style scoped src="./chat.css"></style>
