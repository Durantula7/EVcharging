import { defineStore } from 'pinia';
import {
  deleteChatSession,
  getChatSession,
  listChatSessions,
  patchChatTurn,
  streamChatTurn,
} from '@/api/chat';
import { canMock } from '@/api/mode';
import type {
  ChartEncoding,
  ChartMark,
  ChatMode,
  ChatOutput,
  ChatPlanStep,
  ChatTraceStep,
  ChatResume,
  ChatTurnData,
  ChatTurnRequest,
  ClarifyPayload,
  PersistedSessionDetail,
  PersistedSessionSummary,
  PersistedTurnView,
  StageStep,
} from '@/api/models';
import { useDashboardStore } from './dashboard';

export type TurnViewPatch = {
  dismissed?: boolean;
  selectedOutputId?: string;
  outputs?: Record<string, TurnViewPatch>;
  mark?: ChartMark;
  encoding?: Partial<ChartEncoding>;
  sort?: 'asc' | 'desc' | 'none';
  topN?: number;
  fault?: boolean;
};

export type TurnNode = {
  interrupted?: boolean;
  id: string;
  session: string;
  /** @deprecated Retained optionally for reading legacy persisted turns only. */
  parentId?: string | null;
  question: string;
  result: ChatTurnData;
  date: string;
  /** @deprecated Retained optionally for reading legacy persisted turns only. */
  mode?: ChatMode;
  favorite: boolean;
  time: string;
  view?: TurnViewPatch;
  request?: ChatTurnRequest;
};

export type ChatTurn = TurnNode;

export type SessionSummary = {
  id: string;
  title: string;
  turnCount: number;
  date: string;
  lastTime: string;
  hasFavorite: boolean;
};

export type PendingTurn = {
  question: string;
  steps: StageStep[];
  turnId?: string;
  plan: ChatPlanStep[];
  trace: ChatTraceStep[];
  outputs: ChatOutput[];
  selectedOutputId?: string;
  startedAt?: number;
};

export type PauseState = {
  turnId: string;
  cancelling?: boolean;
  question?: string;
  clarify: ClarifyPayload;
};

type PauseContext = {
  request?: ChatTurnRequest;
  question: string;
  date: string;
};

type PersistedV2 = {
  nodes: Record<string, TurnNode>;
  order?: string[];
  session: string;
  activeId: string;
  date?: string;
};

type LegacyTurn = {
  id?: string;
  session?: string;
  question?: string;
  result?: ChatTurnData;
  date?: string;
  favorite?: boolean;
  time?: string;
};

type LegacyPersisted = {
  turns?: LegacyTurn[];
  active?: string;
  session?: string;
  date?: string;
};

type ChatThreadState = {
  nodes: Record<string, TurnNode>;
  order: string[];
  session: string;
  activeId: string;
  date: string;
  pending: PendingTurn | null;
  pause: PauseState | null;
  error: string;
  failedQuestion: string;
  failedRequest?: ChatTurnRequest;
  stopped?: boolean;
  preview: ChatTurnData | null;
  previewBusy: boolean;
  storageWarning: string;
  loadedDemo: boolean;
  backendSessions: PersistedSessionSummary[];
  hydratedFromBackend: boolean;
  hydrating: boolean;
};

const MAX_RECENT_TURNS = 30;

type VisualResultLike = Pick<ChatTurnData, 'table' | 'chart' | 'chart_type' | 'chart_spec'> & {
  status?: string;
  outputs?: ChatOutput[];
};

export function isVisualResult(result: VisualResultLike | null | undefined): boolean {
  if (!result) return false;
  if (result.status === 'clarify' || result.status === 'boundary') return false;

  if (Array.isArray(result.outputs) && result.outputs.some((o) => isVisualResult(o))) {
    return true;
  }

  const hasTableRows = Boolean(
    result.table && Array.isArray(result.table.rows) && result.table.rows.length > 0,
  );
  if (hasTableRows) return true;

  const hasLegacyChartData = Boolean(
    result.chart &&
      ((Array.isArray(result.chart.rows) && result.chart.rows.length > 0) ||
        (Array.isArray(result.chart.points) && result.chart.points.length > 0)),
  );
  if (hasLegacyChartData) return true;

  if (result.chart_type === 'none') return false;

  const hasSchemaWithSpec = Boolean(
    result.table &&
      Array.isArray(result.table.columns) &&
      result.table.columns.length > 0 &&
      result.chart_spec?.mark,
  );
  if (hasSchemaWithSpec) return true;

  if (result.chart_spec?.mark === 'kpi' && Boolean(result.chart)) return true;

  return false;
}

export function isVisualTurn(turn: TurnNode | VisualResultLike | null | undefined): boolean {
  if (!turn) return false;
  const result = 'result' in turn ? turn.result : turn;
  return isVisualResult(result);
}

function getOrderedSessionTurns(
  state: Pick<ChatThreadState, 'nodes' | 'order' | 'session'>,
  sessionId?: string,
): TurnNode[] {
  const targetSession = sessionId ?? state.session;
  const seen = new Set<string>();
  const out: TurnNode[] = [];

  for (const id of state.order) {
    const node = state.nodes[id];
    if (node && node.session === targetSession) {
      seen.add(id);
      out.push(node);
    }
  }
  for (const node of Object.values(state.nodes)) {
    if (node.session === targetSession && !seen.has(node.id)) {
      out.push(node);
    }
  }
  return out;
}

function viewSnapshot(nodes: TurnNode[]) {
  return new Map(nodes.map(n => [n.id, {view: n.view, favorite: n.favorite}]));
}

function resolveActiveVisualTurn(state: ChatThreadState): TurnNode | null {
  const active = state.activeId ? (state.nodes[state.activeId] ?? null) : null;
  if (active && isVisualTurn(active)) {
    return active;
  }

  const targetSession = active?.session ?? state.session;
  const sessionList = getOrderedSessionTurns(state, targetSession);

  if (active) {
    const activeIdx = sessionList.findIndex((n) => n.id === active.id);
    for (let i = activeIdx - 1; i >= 0; i--) {
      if (isVisualTurn(sessionList[i])) {
        return sessionList[i];
      }
    }
  }

  for (let i = sessionList.length - 1; i >= 0; i--) {
    if (isVisualTurn(sessionList[i])) {
      return sessionList[i];
    }
  }

  return null;
}

function sameStep(a: StageStep, b: StageStep) {
  if (a.batch_id !== b.batch_id) return false;
  if (a.step_id || b.step_id) return a.step_id === b.step_id;
  return a.stage === b.stage && a.task_id === b.task_id && (a.attempt ?? 1) === (b.attempt ?? 1);
}

export function selectedOutput(node?: TurnNode | null): ChatOutput | undefined {
  const outputs = node?.result.outputs;
  return (
    outputs?.find((o) => o.output_id === node?.view?.selectedOutputId) ??
    outputs?.find((o) => o.output_id === node?.result.primary_output_id) ??
    outputs?.[0]
  );
}

export function projectOutput(node: TurnNode, output = selectedOutput(node)): TurnNode {
  if (!output) return node;
  const {status: _status, ...display} = output;
  const taskIds = new Set(output.evidence?.map(e => e.task_id));
  if (output.task_id) taskIds.add(output.task_id);
  for (const task of node.result.plan ?? []) {
    if (task.output_id === output.output_id && task.task_id) taskIds.add(task.task_id);
  }
  const relevant = (item: {task_id?: string | null; output_id?: string | null}) =>
    !item.task_id || taskIds.has(item.task_id) || item.output_id === output.output_id;
  // Never inherit another output's table, SQL or navigation when optional fields are missing.
  return {
    ...node, date: output.link?.date ?? node.date, view: node.view?.outputs?.[output.output_id],
    result: {
      ...display, session_id: node.session, turn_id: node.id,
      sources: output.sources ?? [], link: output.link ?? null,
      trace: output.trace ?? node.result.trace?.filter(t => !!t.task_id && taskIds.has(t.task_id)) ?? [],
      steps: node.result.steps?.filter(relevant), plan: node.result.plan?.filter(relevant),
      outputs: [output], primary_output_id: output.output_id,
    },
  };
}

function cloneStep(step: StageStep): StageStep {
  return {
    step_id: step.step_id, batch_id: step.batch_id,
    task_id: step.task_id, role: step.role, attempt: step.attempt,
    stage: step.stage,
    status: step.status,
    ...(step.elapsed_ms !== undefined ? { elapsed_ms: step.elapsed_ms } : {}),
    ...(step.detail !== undefined ? { detail: step.detail } : {}),
    ...(step.title ? { title: step.title } : {}),
    ...(step.tags?.length ? { tags: [...step.tags] } : {}),
    ...(step.engine ? { engine: step.engine } : {}),
  };
}

function newId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'q-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8);
}

function formatNowTime(): string {
  return new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function formatIsoTime(iso?: string): string {
  if (!iso) return '';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return '';
  return dt.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function sanitizeViewForPatch(view?: TurnViewPatch): PersistedTurnView {
  if (!view) return {};
  const out: PersistedTurnView = {};
  if (view.selectedOutputId) out.selectedOutputId = view.selectedOutputId;
  if (view.outputs) out.outputs = view.outputs;
  if (view.mark !== undefined) out.mark = view.mark;
  if (view.sort !== undefined) out.sort = view.sort;
  if (view.topN !== undefined) out.topN = view.topN;
  if (view.fault !== undefined) out.fault = view.fault;
  if (view.encoding) {
    const enc: Partial<ChartEncoding> = {};
    if (view.encoding.x !== undefined) enc.x = view.encoding.x;
    if (view.encoding.y !== undefined) enc.y = view.encoding.y;
    if (view.encoding.color !== undefined) enc.color = view.encoding.color;
    if (Object.keys(enc).length > 0) out.encoding = enc;
  }
  return out;
}

function isDemoStorage(): boolean {
  return canMock && useDashboardStore().mockEnabled;
}

function storageKeys(): { v2: string; legacy: string } {
  const demo = isDemoStorage();
  return {
    v2: demo ? 'evcharging.chatThread.v2.demo' : 'evcharging.chatThread.v2.api',
    legacy: demo ? 'evcharging.chat.demo' : 'evcharging.chat.api',
  };
}

function retainNodes(
  nodes: Record<string, TurnNode>,
  rawOrder: string[],
): { nodes: Record<string, TurnNode>; order: string[] } {
  const validOrder = rawOrder.filter((id) => Boolean(nodes[id]));
  for (const id of Object.keys(nodes)) {
    if (!validOrder.includes(id)) validOrder.push(id);
  }

  const retained = new Set<string>(validOrder.slice(-MAX_RECENT_TURNS));
  for (const id of validOrder) {
    if (nodes[id]?.favorite) {
      retained.add(id);
    }
  }

  const nextOrder = validOrder.filter((id) => retained.has(id));
  const nextNodes: Record<string, TurnNode> = {};
  for (const id of nextOrder) {
    nextNodes[id] = nodes[id];
  }
  return { nodes: nextNodes, order: nextOrder };
}

function loadStateFromStorage(): ChatThreadState {
  const dashboard = useDashboardStore();
  const { v2, legacy } = storageKeys();
  const fallbackSession = newId();
  const fallbackDate = dashboard.date || '2026-09-07';

  let nodes: Record<string, TurnNode> = {};
  let order: string[] = [];
  let session = fallbackSession;
  let activeId = '';
  let date = fallbackDate;

  try {
    const rawV2 = localStorage.getItem(v2);
    if (rawV2) {
      const parsed = JSON.parse(rawV2) as PersistedV2 | null;
      if (parsed && typeof parsed === 'object' && parsed.nodes && typeof parsed.nodes === 'object') {
        const cleaned = retainNodes(parsed.nodes, Array.isArray(parsed.order) ? parsed.order : Object.keys(parsed.nodes));
        nodes = cleaned.nodes;
        order = cleaned.order;
        session = parsed.session || fallbackSession;
        activeId = parsed.activeId && nodes[parsed.activeId] ? parsed.activeId : '';
        date = parsed.date || fallbackDate;
      }
    } else {
      const rawLegacy = localStorage.getItem(legacy);
      if (rawLegacy) {
        const parsed = JSON.parse(rawLegacy) as LegacyPersisted | null;
        if (parsed && Array.isArray(parsed.turns)) {
          for (const item of parsed.turns) {
            if (!item?.result || !item?.question) continue;
            const id = item.id || newId();
            const sess = item.session || parsed.session || fallbackSession;
            nodes[id] = {
              id,
              session: sess,
              question: item.question,
              result: item.result,
              date: item.date || parsed.date || fallbackDate,
              favorite: Boolean(item.favorite),
              time: item.time || '',
            };
            order.push(id);
          }
          const cleaned = retainNodes(nodes, order);
          nodes = cleaned.nodes;
          order = cleaned.order;
          session = parsed.session || fallbackSession;
          activeId = parsed.active && nodes[parsed.active] ? parsed.active : '';
          date = parsed.date || fallbackDate;

          // Persist migrated v2 state immediately.
          localStorage.setItem(
            v2,
            JSON.stringify({ nodes, order, session, activeId, date }),
          );
        }
      }
    }
  } catch {
    // Keep clean default state if storage is corrupt or unavailable.
  }

  const activeQuestion = activeId ? nodes[activeId]?.question : '';
  if (activeQuestion) {
    dashboard.lastQuestion = activeQuestion;
  } else if (order.length > 0 && !dashboard.lastQuestion) {
    dashboard.lastQuestion = nodes[order[order.length - 1]]?.question || '';
  }

  return {
    nodes,
    order,
    session,
    activeId,
    date,
    pending: null,
    pause: null,
    error: '',
    failedQuestion: '',
    preview: null,
    previewBusy: false,
    storageWarning: '',
    loadedDemo: isDemoStorage(),
    backendSessions: [],
    hydratedFromBackend: false,
    hydrating: false,
  };
}

// Track active request controllers & pause metadata outside Pinia serialized state.
let activeController: AbortController | null = null;

let pauseContext: PauseContext | null = null;
let previewSeq = 0;
let switchSeq = 0;

export const useChatThreadStore = defineStore('chatThread', {
  state: (): ChatThreadState => loadStateFromStorage(),

  getters: {
    activeNode(state): TurnNode | null {
      return state.activeId ? (state.nodes[state.activeId] ?? null) : null;
    },

    activeTurn(state): TurnNode | null {
      return state.activeId ? (state.nodes[state.activeId] ?? null) : null;
    },

    sessionTurns(state): TurnNode[] {
      return getOrderedSessionTurns(state, state.session);
    },

    isVisualTurn(): (turn: TurnNode | ChatTurnData | null | undefined) => boolean {
      return (turn) => isVisualTurn(turn);
    },

    activeVisualTurn(state): TurnNode | null {
      return resolveActiveVisualTurn(state);
    },

    isFallbackVisual(state): boolean {
      const active = state.activeId ? (state.nodes[state.activeId] ?? null) : null;
      const visual = resolveActiveVisualTurn(state);
      return Boolean(active && visual && active.id !== visual.id);
    },

    sessions(state): SessionSummary[] {
      const orderedNodes: TurnNode[] = [];
      const seen = new Set<string>();
      for (const id of state.order) {
        const node = state.nodes[id];
        if (node) {
          seen.add(id);
          orderedNodes.push(node);
        }
      }
      for (const node of Object.values(state.nodes)) {
        if (!seen.has(node.id)) orderedNodes.push(node);
      }

      const bySession = new Map<string, TurnNode[]>();
      for (const node of orderedNodes) {
        const bucket = bySession.get(node.session) ?? [];
        bucket.push(node);
        bySession.delete(node.session);
        bySession.set(node.session, bucket);
      }

      const localById = new Map<string, SessionSummary>();
      const localNewestFirst: SessionSummary[] = [];
      for (const [id, list] of bySession.entries()) {
        const first = list[0];
        const last = list[list.length - 1];
        const item: SessionSummary = {
          id,
          title: first?.question || '未命名会话',
          turnCount: list.length,
          date: last?.date || state.date,
          lastTime: last?.time || '',
          hasFavorite: list.some((n) => n.favorite),
        };
        localById.set(id, item);
        localNewestFirst.unshift(item);
      }

      if (!state.backendSessions.length) {
        return localNewestFirst;
      }

      const merged: SessionSummary[] = [];
      const included = new Set<string>();

      // Include any local-only sessions (e.g. unsynced or newly created) first
      const backendIds = new Set(state.backendSessions.map((s) => s.session_id));
      for (const local of localNewestFirst) {
        if (!backendIds.has(local.id)) {
          included.add(local.id);
          merged.push(local);
        }
      }

      // Include backend sessions in server updated_at DESC order, enriched with local hydration info
      for (const remote of state.backendSessions) {
        if (included.has(remote.session_id)) continue;
        included.add(remote.session_id);
        const local = localById.get(remote.session_id);
        const remoteDate = remote.updated_at?.slice(0, 10);
        const validRemoteDate = remoteDate && /^\d{4}-\d{2}-\d{2}$/.test(remoteDate) ? remoteDate : state.date;
        merged.push({
          id: remote.session_id,
          title: remote.title || local?.title || '未命名会话',
          turnCount: local ? Math.max(local.turnCount, remote.turn_count) : remote.turn_count,
          date: local?.date || validRemoteDate,
          lastTime: local?.lastTime || formatIsoTime(remote.updated_at),
          hasFavorite: local?.hasFavorite ?? false,
        });
      }

      return merged;
    },

    shown(state): ChatTurnData | null {
      const node = state.activeId ? state.nodes[state.activeId] : undefined;
      return node?.result ?? state.preview ?? null;
    },
  },

  actions: {
    persist() {
      const { v2 } = storageKeys();
      try {
        const cleaned = retainNodes(this.nodes, this.order);
        this.nodes = cleaned.nodes;
        this.order = cleaned.order;
        if (this.activeId && !this.nodes[this.activeId]) {
          this.activeId = '';
        }
        localStorage.setItem(
          v2,
          JSON.stringify({
            nodes: this.nodes,
            order: this.order,
            session: this.session,
            activeId: this.activeId,
            date: this.date,
          } satisfies PersistedV2, (key, value) => {
            // Server-owned records can include hundreds of grid observations.
            // Follow-ups rely on backend session memory, so never duplicate raw evidence in localStorage.
            if (key === 'snapshot' && value) return {
              question: value.question, context: value.context, model_usage: value.model_usage, saved: value.saved,
            };
            return value;
          }),
        );
        this.storageWarning = '';
      } catch {
        this.storageWarning = '当前浏览器无法保存记录';
      }
    },

    syncModeStorage() {
      ++switchSeq;
      this.abortPending();
      pauseContext = null;
      const loaded = loadStateFromStorage();
      this.nodes = loaded.nodes;
      this.order = loaded.order;
      this.session = loaded.session;
      this.activeId = loaded.activeId;
      this.date = loaded.date;
      this.pending = null;
      this.pause = null;
      this.stopped = false;
      this.error = '';
      this.failedQuestion = '';
      this.preview = null;
      this.previewBusy = false;
      this.storageWarning = '';
      this.loadedDemo = loaded.loadedDemo;
      this.backendSessions = [];
      this.hydratedFromBackend = false;
      this.hydrating = false;
    },

    applyPersistedSession(detail: PersistedSessionDetail, options?: {
      activate?: boolean;
      before?: ReturnType<typeof viewSnapshot>;
    }) {
      const sortedTurns = [...(detail.turns ?? [])].sort((a, b) => a.turn_index - b.turn_index);
      const sessionId = detail.session_id;
      const local = getOrderedSessionTurns(this, sessionId);
      const localOnly = local.filter(node => node.interrupted && !sortedTurns.some(rec => rec.turn_id === node.id));
      // A user may switch a visible chart while a background refresh is still in flight.
      // Keep those edits while still applying the authoritative pause and answer.
      const edits = viewSnapshot(local);

      // Remove stale nodes belonging to this session before inserting authoritative SQLite rows
      const keptOrder: string[] = [];
      for (const id of this.order) {
        const node = this.nodes[id];
        if (!node || node.session === sessionId) {
          delete this.nodes[id];
        } else {
          keptOrder.push(id);
        }
      }
      for (const id of Object.keys(this.nodes)) {
        if (this.nodes[id]?.session === sessionId) {
          delete this.nodes[id];
        }
      }
      this.order = keptOrder;

      let lastNode: TurnNode | null = null;
      for (const rec of sortedTurns) {
        if (!rec?.turn_id || !rec.result) continue;
        const before = options?.before?.get(rec.turn_id);
        const current = edits.get(rec.turn_id);
        const steps = Array.isArray(rec.result.steps) ? rec.result.steps.map(cloneStep) : [];
        const cleanView =
          rec.view && typeof rec.view === 'object' && Object.keys(rec.view).length > 0
            ? { ...rec.view }
            : undefined;
        const node: TurnNode = {
          id: rec.turn_id,
          session: sessionId,
          question: rec.question || '',
          result: {
            ...rec.result,
            turn_id: rec.turn_id,
            session_id: sessionId,
            steps,
          },
          date: rec.date || this.date,
          favorite: before && current && before.favorite !== current.favorite ? current.favorite : Boolean(rec.favorite),
          time: formatIsoTime(rec.created_at) || formatIsoTime(rec.updated_at),
          view: before && current && before.view !== current.view ? current.view : cleanView,
        };
        this.nodes[node.id] = node;
        this.order.push(node.id);
        lastNode = node;
      }
      for (const node of localOnly) {
        this.nodes[node.id] = node;
        this.order.push(node.id);
      }

      // Sync summary entry in backendSessions
      const existingIdx = this.backendSessions.findIndex((s) => s.session_id === sessionId);
      const nextSummary: PersistedSessionSummary = {
        session_id: sessionId,
        title: detail.title || sortedTurns[0]?.question || '未命名会话',
        turn_count: sortedTurns.length,
        created_at: detail.created_at,
        updated_at: detail.updated_at,
        last_question: sortedTurns[sortedTurns.length - 1]?.question,
      };
      if (existingIdx >= 0) {
        this.backendSessions[existingIdx] = nextSummary;
      } else {
        this.backendSessions.unshift(nextSummary);
      }

      if (options?.activate && lastNode) {
        this.session = sessionId;
        this.pause = null;
        pauseContext = null;
        const canResume = detail.pause_turn_id === undefined || detail.pause_turn_id === lastNode.id;
        if (canResume && lastNode.result.status === 'clarify' && lastNode.result.clarify && !lastNode.view?.dismissed) {
          const result = lastNode.result;
          this.pause = {
            turnId: lastNode.id,
            clarify: lastNode.result.clarify,
            question: lastNode.question,
          };
          pauseContext = {
            question: lastNode.question,
            date: lastNode.date,
            request: {
              session_id: sessionId,
              message: lastNode.question,
              context: result.snapshot?.context ?? { date: lastNode.date },
            },
          };
        }
        if (!this.activeId || !this.nodes[this.activeId] || this.nodes[this.activeId].session !== sessionId) {
          this.activeId = lastNode.id;
        }
        this.date = lastNode.date || this.date;
        useDashboardStore().lastQuestion = this.nodes[this.activeId]?.question || lastNode.question;
      }
      this.persist();
    },

    async hydrateFromBackend(options?: { force?: boolean }): Promise<void> {
      if (isDemoStorage()) return;
      if (this.hydrating) return;
      if (this.hydratedFromBackend && !options?.force) return;

      const sessionBefore = this.session;
      const seq = switchSeq;
      const before = viewSnapshot(getOrderedSessionTurns(this));
      const hadLocalTurns = before.size > 0;

      this.hydrating = true;
      try {
        const list = await listChatSessions(50);
        if (seq !== switchSeq) return;
        this.backendSessions = list;
        this.hydratedFromBackend = true;
        if (!list.length) return;
        if (this.pending || this.session !== sessionBefore) return;

        const currentInBackend = list.find((s) => s.session_id === this.session);
        const targetSessionId = currentInBackend
          ? currentInBackend.session_id
          : !hadLocalTurns
            ? list[0].session_id
            : null;
        if (!targetSessionId) return;

        const detail = await getChatSession(targetSessionId);
        if (!detail || detail.session_id !== targetSessionId || !detail.turns?.length || seq !== switchSeq) return;
        if (this.pending || this.session !== sessionBefore) return;

        this.applyPersistedSession(detail, {
          before,
          activate: !hadLocalTurns || this.session === detail.session_id,
        });
      } catch {
        // Gracefully fall back to localStorage when backend session API is unavailable.
      } finally {
        this.hydrating = false;
      }
    },

    syncModeStorageIfNeeded() {
      if (this.loadedDemo !== isDemoStorage()) {
        this.syncModeStorage();
      }
    },

    buildRequestContext() {
      const dashboard = useDashboardStore();
      const hasTurns = getOrderedSessionTurns(this, this.session).length > 0;
      // Follow-up turns rely on backend session memory; never inject a hidden date selector value.
      if (hasTurns) return {};
      return {
        page: dashboard.lastPage,
        slot: dashboard.slot,
        district: dashboard.focusDistrict || undefined,
        street: dashboard.focusStreet || undefined,
        grid_id: dashboard.selectedGridId || undefined,
        metric: dashboard.metric,
      };
    },

    selectOutput(id: string, key: string) {
      if (this.pending) {
        if (this.pending.outputs.some((o) => o.output_id === key)) this.pending.selectedOutputId = key;
        return;
      }
      if (!this.nodes[id]?.result.outputs?.some((o) => o.output_id === key)) return;
      this.setView(id, { selectedOutputId: key });
    },

    async executeTurn(
      req: ChatTurnRequest,
      displayQuestion: string,
      requestedDate: string,
    ): Promise<ChatTurnData | null> {
      if (req.session_id !== this.session || this.pending) return null;
      ++switchSeq;
      this.hydrating = false;
      const controller = new AbortController();
      activeController = controller;
      this.stopped = false;
      this.failedRequest = undefined;

      this.error = '';
      this.failedQuestion = '';
      this.pending = {
        question: displayQuestion,
        steps: [],
        plan: [],
        trace: [],
        outputs: [],
        startedAt: Date.now(),
      };

      try {
        const result = await streamChatTurn(req, {
          signal: controller.signal,
          onEvent: (ev) => {
            if (!this.pending || activeController !== controller || controller.signal.aborted) return;
            if (ev.type === 'start') {
              this.pending.turnId = ev.turn_id;
              return;
            }
            if (ev.type === 'plan') {
              this.pending.plan = ev.plan;
              return;
            }
            if (ev.type === 'trace' && (ev.step || ev.trace)) {
              const trace = (ev.step ?? ev.trace)!;
              if (!trace.trace_id || !this.pending.trace.some(t => t.trace_id === trace.trace_id)) {
                this.pending.trace.push(trace);
              }
              return;
            }
            // Legacy text deltas and bare partial tables are drafts. Only successful
            // per-output receipts may become visible before the authoritative final.
            if (ev.type === 'partial' && ev.output) {
              if (ev.output.status !== 'ok' || ev.output.verified === false || !ev.output.output_id) return;
              const index = this.pending.outputs.findIndex((o) => o.output_id === ev.output?.output_id);
              if (index < 0) this.pending.outputs.push(ev.output);
              else this.pending.outputs[index] = ev.output;
              return;
            }
            if (ev.type === 'step') {
              const idx = this.pending.steps.findIndex((s) => sameStep(s, ev));
              const prev = idx >= 0 ? this.pending.steps[idx] : undefined;
              const mergedTags = ev.tags?.length
                ? [...ev.tags]
                : prev?.tags?.length
                  ? [...prev.tags]
                  : undefined;
              const engine = ev.engine ?? prev?.engine;
              const stepObj: StageStep = {
                step_id: ev.step_id, batch_id: ev.batch_id,
                task_id: ev.task_id, role: ev.role, attempt: ev.attempt,
                stage: ev.stage,
                status: ev.status,
                elapsed_ms: ev.elapsed_ms ?? prev?.elapsed_ms,
                detail: ev.detail !== undefined ? ev.detail : prev?.detail,
                ...(ev.title || prev?.title ? { title: ev.title || prev?.title } : {}),
                ...(mergedTags ? { tags: mergedTags } : {}),
                ...(engine ? { engine } : {}),
              };
              if (idx >= 0) {
                this.pending.steps[idx] = stepObj;
              } else {
                this.pending.steps.push(stepObj);
              }
              return;
            }
          },
        });

        if (activeController !== controller || controller.signal.aborted || req.session_id !== this.session) return null;
        if (!result.turn_id || result.session_id !== req.session_id ||
            (this.pending.turnId && this.pending.turnId !== result.turn_id)) {
          throw new Error('问答响应标识不匹配，结果未保存。');
        }
        const resolvedId = result.turn_id;
        if (req.resume) {
          if (result.snapshot?.saved === false) {
            throw new Error(result.answer || '本次补充尚未保存，请重试。');
          }
          this.pause = null;
          pauseContext = null;
        }

        if (result.status === 'clarify' && result.clarify && !result.outputs?.length) {
          const original = result.snapshot?.question || displayQuestion;
          this.pause = {
            turnId: resolvedId,
            clarify: result.clarify,
            question: original,
          };
          pauseContext = {
            request: req,
            question: original,
            date: requestedDate,
          };
          return result;
        }

        const liveSteps = this.pending?.steps ?? [];
        const mergedSteps: StageStep[] = result.steps?.length
          ? result.steps.map((step) => {
              const live = liveSteps.find((s) => sameStep(s, step));
              const title = step.title || live?.title;
              const tags = step.tags?.length
                ? [...step.tags]
                : live?.tags?.length
                  ? [...live.tags]
                  : undefined;
              return cloneStep({
                ...step,
                ...(title ? { title } : {}),
                ...(tags ? { tags } : {}),
              });
            })
          : liveSteps.map(cloneStep);
        const finalResult: ChatTurnData = {
          ...result,
          turn_id: resolvedId,
          session_id: req.session_id,
          plan: result.plan ?? this.pending?.plan,
          trace: result.trace?.length ? result.trace : this.pending?.trace ?? [],
          steps: mergedSteps,
        };

        this.nodes[resolvedId] = {
          id: resolvedId,
          session: this.session,
          question: displayQuestion,
          result: finalResult,
          request: req,
          date: finalResult.link?.date ?? requestedDate,
          view: { selectedOutputId: this.pending?.selectedOutputId ?? finalResult.primary_output_id ?? undefined },
          favorite: false,
          time: formatNowTime(),
        };
        if (!this.order.includes(resolvedId)) {
          this.order.push(resolvedId);
        }
        this.activeId = resolvedId;
        this.preview = null;
        useDashboardStore().lastQuestion = displayQuestion;

        if (!isDemoStorage()) {
          const nowIso = new Date().toISOString();
          const currentTurns = getOrderedSessionTurns(
            { nodes: this.nodes, order: this.order, session: this.session },
            this.session,
          );
          const existing = this.backendSessions.find((s) => s.session_id === this.session);
          const summary: PersistedSessionSummary = {
            session_id: this.session,
            title: existing?.title || currentTurns[0]?.question || displayQuestion,
            turn_count: Math.max(currentTurns.length, (existing?.turn_count ?? 0) + 1),
            created_at: existing?.created_at || nowIso,
            updated_at: nowIso,
            last_question: displayQuestion,
          };
          this.backendSessions = [
            summary,
            ...this.backendSessions.filter((s) => s.session_id !== this.session),
          ];
        }

        this.persist();
        return finalResult;
      } catch (err) {
        if (activeController === controller && !controller.signal.aborted) {
          this.retainVerifiedOutputs();
          this.failedRequest = req;
          this.error = (err as Error).message || '请求失败';
          this.failedQuestion = req.resume ? '' : req.message;
          if (req.resume && this.error.startsWith('[PAUSE_EXPIRED]')) {
            this.pause = null;
            pauseContext = null;
          }
        }
        return null;
      } finally {
        if (activeController === controller) {
          activeController = null;
          this.pending = null;
        }
      }
    },

    async ask(text: string): Promise<ChatTurnData | null> {
      const q = text.trim();
      if (!q || this.pending || this.pause) return null;

      const requestedDate = this.date;
      const context = this.buildRequestContext();

      const req: ChatTurnRequest = {
        session_id: this.session,
        message: q,
        context,
      };

      return this.executeTurn(req, q, requestedDate);
    },

    async resume(choice: { choiceId?: string; text?: string }): Promise<ChatTurnData | null> {
      if (!this.pause || this.pending || this.pause.cancelling) return null;

      const currentPause = this.pause;
      const ctx = pauseContext ?? {
        question: '',
        date: this.date,
      };

      const selectedOption = currentPause.clarify.options.find((o) => o.id === choice.choiceId);
      const freeText = (choice.text ?? '').trim();
      const message = freeText || selectedOption?.label || '按默认继续';

      const resumePayload: ChatResume = {
        turn_id: currentPause.turnId,
        choice_id: choice.choiceId ?? null,
        text: freeText || selectedOption?.label || null,
      };

      const displayQuestion =
        ctx.question && message !== '按默认继续'
          ? `${ctx.question} · ${message}`
          : ctx.question || message;

      const req: ChatTurnRequest = {
        session_id: this.session,
        message,
        context: ctx.request?.context ?? this.buildRequestContext(),
        resume: resumePayload,
      };

      return this.executeTurn(req, displayQuestion, ctx.date);
    },

    open(id: string) {
      if (this.pending) return;
      const node = this.nodes[id];
      if (!node) return;
      // Focusing a turn in the current session ONLY updates the right workbench focus
      // and never alters session state or next-message memory.
      if (node.session === this.session) {
        this.activeId = node.id;
        this.error = '';
        this.persist();
        return;
      }
      ++switchSeq;
      this.pause = null;
      pauseContext = null;
      this.session = node.session;
      this.activeId = node.id;
      this.date = node.date;
      this.error = '';
      this.persist();
    },

    focusTurn(id: string) {
      this.open(id);
    },

    async switchSession(sessionId: string): Promise<void> {
      if (this.pending || !sessionId) return;
      const seq = ++switchSeq;
      this.stopped = false;
      const localList = getOrderedSessionTurns(
        { nodes: this.nodes, order: this.order, session: this.session },
        sessionId,
      );
      const before = viewSnapshot(localList);
      if (localList.length > 0) {
        const latest = localList[localList.length - 1];
        this.pause = null;
        pauseContext = null;
        this.session = sessionId;
        this.activeId = latest.id;
        this.date = latest.date;
        this.error = '';
        this.persist();
        if (isDemoStorage()) return;
      }

      if (!isDemoStorage()) {
        this.hydrating = true;
        try {
          const detail = await getChatSession(sessionId);
          if (seq !== switchSeq || this.pending) return;
          if (detail?.session_id === sessionId && detail.turns?.length) {
            this.pause = null;
            pauseContext = null;
            this.error = '';
            this.applyPersistedSession(detail, { activate: true, before });
          }
        } catch {
          // Keep local state if backend fetch fails.
        } finally {
          if (seq === switchSeq) {
            this.hydrating = false;
          }
        }
      }
    },

    async deleteSession(sessionId: string): Promise<void> {
      if (this.pending || !sessionId) return;
      const seq = ++switchSeq;
      if (!isDemoStorage()) {
        try {
          await deleteChatSession(sessionId);
        } catch (err) {
          if (seq === switchSeq) this.error = (err as Error).message || '会话删除失败';
          return;
        }
        if (seq !== switchSeq || this.pending) return;
      }
      const remainingOrder: string[] = [];
      for (const id of this.order) {
        const node = this.nodes[id];
        if (!node || node.session === sessionId) {
          delete this.nodes[id];
        } else {
          remainingOrder.push(id);
        }
      }
      for (const id of Object.keys(this.nodes)) {
        if (this.nodes[id]?.session === sessionId) {
          delete this.nodes[id];
        }
      }
      this.order = remainingOrder;
      this.backendSessions = this.backendSessions.filter((s) => s.session_id !== sessionId);

      if (this.session === sessionId) {
        this.pause = null;
        pauseContext = null;
        const lastId = this.order[this.order.length - 1];
        if (lastId && this.nodes[lastId]) {
          this.session = this.nodes[lastId].session;
          this.activeId = lastId;
          this.date = this.nodes[lastId].date;
        } else {
          this.session = newId();
          this.activeId = '';
        }
      }
      this.persist();

    },

    toggleFavorite(id?: string) {
      const targetId = id ?? this.activeId;
      const node = targetId ? this.nodes[targetId] : undefined;
      if (!node) return;
      node.favorite = !node.favorite;
      this.persist();
      if (!isDemoStorage()) {
        void patchChatTurn(node.id, { favorite: node.favorite }).catch(() => {});
      }
    },

    startOver() {
      if (this.pending) return;
      ++switchSeq;
      this.stopped = false;
      this.pause = null;
      pauseContext = null;
      this.session = newId();
      this.activeId = '';
      this.error = '';
      this.failedQuestion = '';
      this.preview = null;
      this.persist();
    },

    setView(id: string, patch: TurnViewPatch) {
      const node = this.nodes[id];
      if (!node) return;
      node.view = {
        ...node.view,
        ...patch,
        encoding: patch.encoding ? { ...node.view?.encoding, ...patch.encoding } : node.view?.encoding,
      };
      this.persist();
      if (!isDemoStorage()) {
        void patchChatTurn(node.id, { view: sanitizeViewForPatch(node.view) }).catch(() => {});
      }
    },

    updateTurnView(id: string, patch: TurnViewPatch) {
      const node = this.nodes[id];
      const key = selectedOutput(node)?.output_id;
      if (!key) return this.setView(id, patch);
      const views = node.view?.outputs ?? {};
      const prev = views[key];
      const encoding = patch.encoding ? { ...prev?.encoding, ...patch.encoding } : prev?.encoding;
      this.setView(id, { outputs: { ...views, [key]: { ...prev, ...patch, encoding } } });
    },

    async retryFailed(): Promise<ChatTurnData | null> {
      if (!this.failedQuestion || this.pending || this.pause) return null;
      const req = this.failedRequest;
      if (!req || req.session_id !== this.session) return null;
      const date = typeof req.context?.date === 'string' ? req.context.date : this.date;
      return this.executeTurn(req, req.message, date);
    },

    retainVerifiedOutputs() {
      const pending = this.pending;
      const id = pending?.turnId;
      if (!pending || !id || !pending.outputs.length) return;
      const outputs = pending.outputs;
      this.nodes[id] = {
        id, session: this.session, question: pending.question, interrupted: true,
        time: formatNowTime(), date: this.date, favorite: false,
        view: {selectedOutputId: pending.selectedOutputId},
        result: {
          session_id: this.session, turn_id: id, status: 'partial', outputs,
          primary_output_id: outputs[0].output_id,
          answer: outputs.map(output => output.answer).join('\n'),
          steps: pending.steps.filter(step => step.status !== 'running'),
          trace: pending.trace, plan: pending.plan.filter(task => task.status !== 'pending'),
          link: null, sources: [],
        },
      };
      if (!this.order.includes(id)) this.order.push(id);
      this.activeId = id;
      this.persist();
    },

    abortPending() {
      if (activeController) {
        this.retainVerifiedOutputs();
        this.stopped = true;
        activeController.abort(new DOMException('已取消当前问答', 'AbortError'));
        activeController = null;
      }
      this.pending = null;
    },

    async cancelPause() {
      const pause = this.pause;
      if (!pause || pause.cancelling || this.pending) return;
      pause.cancelling = true;
      try {
        if (!isDemoStorage()) {
          const turn = await patchChatTurn(pause.turnId, { cancel_pause: true, session_id: this.session });
          if (this.pause !== pause) return;
          if (!turn || turn.session_id !== this.session || turn.turn_id !== pause.turnId ||
              turn.status === 'clarify' || turn.result?.clarify) {
            throw new Error('未收到取消确认，请重试或刷新会话。');
          }
          const node = this.nodes[pause.turnId];
          if (node) node.result = turn.result;
        }
        this.pause = null;
        pauseContext = null;
        this.error = '';
        this.persist();
      } catch (err) {
        if (this.pause !== pause) return;
        this.error = (err as Error).message || '取消失败，请重试。';
        if (this.error.startsWith('[PAUSE_EXPIRED]')) {
          this.pause = null;
          pauseContext = null;
        }
      } finally {
        pause.cancelling = false;
      }
    },

    async loadPreview(question: string, previewDate?: string) {
      const seq = ++previewSeq;
      this.preview = null;
      this.previewBusy = false;
      if (!isDemoStorage() || this.activeId || this.pending || this.error) return;

      this.previewBusy = true;
      try {
        const result = await streamChatTurn({
          session_id: 'preview',
          message: question,
          context: { date: previewDate || this.date },
        });
        // Never insert auto-preview into nodes.
        if (seq === previewSeq && !this.activeId && !this.pending) {
          this.preview = result;
        }
      } catch {
        // Optional demo preview fails silently when demo files are absent.
      } finally {
        if (seq === previewSeq) {
          this.previewBusy = false;
        }
      }
    },
  },
});
