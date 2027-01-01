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
  ChatOutput,
  ChatFocus,
  ChatProgress,
  ResultViewData,
  ChatResume,
  ChatTurnData,
  ChatTurnRequest,
  ClarifyPayload,
  PersistedSessionDetail,
  PersistedSessionSummary,
  PersistedTurnView,
} from '@/api/models';
import { useDashboardStore } from './dashboard';

export type TurnViewPatch = PersistedTurnView;

export type TurnNode = {
  interrupted?: boolean;
  id: string;
  session: string;
  question: string;
  result: ChatTurnData;
  date: string;
  favorite: boolean;
  time: string;
  view?: TurnViewPatch;
};

export type SessionSummary = {
  id: string;
  title: string;
  turnCount: number;
  date: string;
  lastTime: string;
  hasFavorite: boolean;
  archived?: boolean;
};

export type PendingTurn = {
  question: string;
  progress: ChatProgress[];
  turnId?: string;
  outputs: ChatOutput[];
  selectedOutputId?: string;
};

export type PauseState = {
  turnId: string;
  cancelling?: boolean;
  question?: string;
  date?: string;
  context?: ChatTurnRequest['context'];
  followup?: boolean;
  clarify: ClarifyPayload;
};

function pauseFor(result: ChatTurnData, question: string, date: string, context: ChatTurnRequest['context'] = {}): PauseState | null {
  if (result.archived || !result.clarify || (result.status !== 'clarify' && result.status !== 'partial')) return null;
  return {
    turnId: result.turn_id,
    clarify: result.clarify,
    followup: result.status === 'partial',
    question: result.outputs.length ? undefined : question,
    date, context,
  };
}

type LocalHistory = {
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
  focus: ChatFocus | null;
  pause: PauseState | null;
  error: string;
  failedQuestion: string;
  failedRequest?: ChatTurnRequest;
  failedTurnId?: string;
  stopped?: boolean;
  storageWarning: string;
  loadedDemo: boolean;
  backendSessions: PersistedSessionSummary[];
  deleting: Set<string>;
  deleted: Set<string>;
  hydratedFromBackend: boolean;
  hydrating: boolean;
};

const MAX_RECENT_TURNS = 30;

type VisualResultLike = Pick<ResultViewData, 'table' | 'chart' | 'chart_type' | 'chart_spec'> & {
  status?: string;
  outputs?: ChatOutput[];
};

export function isVisualResult(result: VisualResultLike | null | undefined): boolean {
  if (!result) return false;
  if (result.status && !['answered','partial','ok'].includes(result.status)) return false;

  if (Array.isArray(result.outputs)) return result.outputs.some(isVisualResult);

  const hasTableRows = Boolean(
    result.table && Array.isArray(result.table.rows) && result.table.rows.length > 0,
  );
  if (hasTableRows) return true;

  const hasChartData = Boolean(
    result.chart &&
      ((Array.isArray(result.chart.rows) && result.chart.rows.length > 0) ||
        (Array.isArray(result.chart.points) && result.chart.points.length > 0)),
  );
  if (hasChartData) return true;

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

export function displayOutputs(node?: TurnNode | null): ChatOutput[] {
  const outputs = node?.result.outputs ?? [];
  if (!node || !outputs.length) return outputs;
  if (node.result.status === 'answered' && !(node.result.unmet?.length)) {
    const hasValid = outputs.some((o) => o.status === 'ok' || o.status === 'partial');
    if (hasValid) {
      const filtered = outputs.filter(
        (o) => !(o.status === 'insufficient' && !(o.sources?.length) && !(o.table?.rows?.length)),
      );
      if (filtered.length) return filtered;
    }
  }
  return outputs;
}

export function selectedOutput(node?: TurnNode | null): ChatOutput | undefined {
  const outputs = displayOutputs(node);
  return (
    outputs.find((o) => o.result_id === node?.view?.selectedOutputId) ??
    outputs.find((o) => o.result_id === node?.result.primary_result_id) ??
    outputs[0]
  );
}

export type ProjectedTurn = Omit<TurnNode, 'result'> & { result: ResultViewData & Partial<ChatOutput> };

export function projectOutput(node: TurnNode, output = selectedOutput(node)): ProjectedTurn {
  return {
    ...node,
    date: output?.link?.date ?? node.date,
    view: output ? node.view?.outputs?.[output.result_id] : node.view,
    result: {
      ...(output ?? { answer: node.result.answer, trace: [], sources: [], link: null }),
      ...(node.result.reconciliation ? { reconciliation: node.result.reconciliation } : {}),
      ...(node.result.reconciliation_requested ? { reconciliation_requested: true } : {}),
    },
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

function storageKeys(demo = isDemoStorage()) {
  return {
    current: demo ? 'evcharging.chatThread.v3.demo' : 'evcharging.chatThread.v3.api',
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

// Local-only history never becomes live conversation memory. Whitelist display fields
// so old requests and execution controls cannot be serialized into a new session.
function archiveLocalTurn(node: TurnNode): TurnNode {
  type OldResult = ResultViewData & Partial<ChatOutput> & {output_id?: string};
  const record = node.result as unknown as OldResult & {outputs?: OldResult[]; primary_output_id?: string};
  const items = record.outputs?.length ? record.outputs : [record];
  const outputs: ChatOutput[] = items.map((o, i) => ({
    result_id: o.output_id || String(i + 1), title: o.title || o.chart_spec?.title || node.question,
    status: record.outputs?.length && o.status ? o.status : 'ok', query_method: o.query_method || 'unknown',
    answer: o.answer || '', link: o.link ?? null, map_spec: o.map_spec ?? null, sources: o.sources ?? [],
    table: o.table, chart: o.chart, chart_type: o.chart_type, chart_spec: o.chart_spec,
    window: o.window, limitations: o.limitations,
    facts: o.facts && {
      data_freshness: o.facts.data_freshness, data_fallback: o.facts.data_fallback,
      forecast_context: o.facts.forecast_context, model_experiment: o.facts.model_experiment,
    },
    sql: o.sql, semantic: o.semantic, highlights: o.highlights, checks: o.checks, evidence: o.evidence,
    trace: (o.trace ?? []).map(({tool, summary, source, sql, row_count}) => ({tool, summary, source, sql, row_count})),
  }));
  const {id, session, date, question, time, favorite, view} = node;
  return { id, session, date, question, time, favorite, view, result: {
    contract_version: 2, archived: true, turn_id: id, session_id: session,
    status: 'answered', answer: record.answer || '', outputs,
    primary_result_id: record.primary_output_id || outputs[0]?.result_id,
    progress: [], unmet: [], usage: null, follow_up_questions: [],
  }};
}

function loadStateFromStorage(): ChatThreadState {
  const dashboard = useDashboardStore();
  const { current, v2, legacy } = storageKeys();
  const fallbackSession = newId();
  const fallbackDate = dashboard.date || '2026-09-07';

  let nodes: Record<string, TurnNode> = {};
  let order: string[] = [];
  let session = fallbackSession;
  let activeId = '';
  let date = fallbackDate;

  try {
    const rawV2 = localStorage.getItem(current) ?? localStorage.getItem(v2);
    if (rawV2) {
      const parsed = JSON.parse(rawV2) as LocalHistory | null;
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
        }
      }
    }
  } catch {
    // Keep clean default state if storage is corrupt or unavailable.
  }

  // One corrupted cache entry should not prevent other sessions from opening.
  order = order.filter(id => {
    const node = nodes[id];
    try {
      if (!node?.result || node.id !== id) throw new Error();
      if (node.result.contract_version !== 2) nodes[id] = archiveLocalTurn(node);
      const {outputs, progress, unmet} = nodes[id].result;
      if (![outputs, progress, unmet].every(Array.isArray)) throw new Error();
      return true;
    } catch {
      delete nodes[id];
      return false;
    }
  });
  if (!nodes[activeId]) activeId = '';
  return {
    nodes,
    order,
    session,
    activeId,
    date,
    pending: null,
    focus: null,
    pause: null,
    error: '',
    failedQuestion: '',
    storageWarning: '',
    loadedDemo: isDemoStorage(),
    backendSessions: [],
    deleting: new Set(),
    deleted: new Set(),
    hydratedFromBackend: false,
    hydrating: false,
  };
}

// Track active request controllers outside Pinia serialized state.
let activeController: AbortController | null = null;
let switchSeq = 0;

export const useChatThreadStore = defineStore('chatThread', {
  state: (): ChatThreadState => loadStateFromStorage(),

  getters: {
    archived(state): boolean {
      return state.backendSessions.some(s => s.session_id === state.session && s.archived) ||
        getOrderedSessionTurns(state).some(n => n.result.archived);
    },

    focusTitle(state): string {
      const ref = state.focus;
      const node = ref && state.nodes[ref.turn_id];
      return node ? node.result.outputs.find(o => o.result_id === ref?.result_id)?.title || '' : '';
    },

    activeTurn(state): TurnNode | null {
      return state.activeId ? (state.nodes[state.activeId] ?? null) : null;
    },

    sessionTurns(state): TurnNode[] {
      return getOrderedSessionTurns(state, state.session);
    },

    activeVisualTurn(state): TurnNode | null {
      return resolveActiveVisualTurn(state);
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
          archived: list.some(n => n.result.archived),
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
          archived: remote.archived ?? local?.archived,
          hasFavorite: local?.hasFavorite ?? false,
        });
      }

      return merged;
    },

  },

  actions: {
    persist() {
      const { current } = storageKeys(this.loadedDemo);
      try {
        const cleaned = retainNodes(this.nodes, this.order);
        this.nodes = cleaned.nodes;
        this.order = cleaned.order;
        if (this.activeId && !this.nodes[this.activeId]) {
          this.activeId = '';
        }
        localStorage.setItem(
          current,
          JSON.stringify({
            nodes: this.nodes,
            order: this.order,
            session: this.session,
            activeId: this.activeId,
            date: this.date,
          } satisfies LocalHistory),
        );
        this.storageWarning = '';
      } catch {
        this.storageWarning = '当前浏览器无法保存记录';
      }
    },

    syncModeStorage() {
      ++switchSeq;
      this.abortPending();
      const loaded = loadStateFromStorage();
      this.focus = null;
      this.failedRequest = undefined;
      this.failedTurnId = undefined;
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
      this.storageWarning = '';
      this.loadedDemo = loaded.loadedDemo;
      this.backendSessions = [];
      this.deleting = loaded.deleting;
      this.deleted = loaded.deleted;
      this.hydratedFromBackend = false;
      this.hydrating = false;
    },

    applyPersistedSession(detail: PersistedSessionDetail, options?: {
      activate?: boolean;
      before?: ReturnType<typeof viewSnapshot>;
    }) {
      const sortedTurns = [...(detail.turns ?? [])].sort((a, b) => a.turn_index - b.turn_index);
      const sessionId = detail.session_id;
      if (this.deleted.has(sessionId)) return;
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
            archived: detail.archived || rec.result.archived,
          },
          date: rec.date || this.date,
          favorite: before && current && before.favorite !== current.favorite ? current.favorite : Boolean(rec.favorite),
          time: formatIsoTime(rec.created_at) || formatIsoTime(rec.updated_at),
          view: before && current && before.view !== current.view ? current.view : cleanView,
        };
        if (current?.view?.dismissed && node.result.clarify) {
          node.view = { ...node.view, dismissed: true };
        }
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
        archived: detail.archived,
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
        if (this.session !== sessionId || detail.archived) this.focus = null;
        this.session = sessionId;
        const canResume = detail.pause_turn_id === undefined || detail.pause_turn_id === lastNode.id;
        this.pause = canResume && !lastNode.view?.dismissed
          ? pauseFor(lastNode.result, lastNode.question, lastNode.date) : null;
        if (!this.pause && lastNode.id === this.failedTurnId && (this.failedRequest?.resume || this.failedRequest?.followup)) {
          this.activeId = lastNode.id;
          this.error = '';
          this.failedTurnId = undefined;
          this.failedRequest = undefined;
        }
        if (!this.activeId || !this.nodes[this.activeId] || this.nodes[this.activeId].session !== sessionId) {
          this.activeId = lastNode.id;
        }
        this.date = lastNode.date || this.date;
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
        const list = (await listChatSessions(50)).filter(s => !this.deleted.has(s.session_id));
        if (seq !== switchSeq) return;
        this.backendSessions = list;
        this.hydratedFromBackend = true;
        if (!list.length) return;
        if (this.pending || this.session !== sessionBefore) return;

        const currentInBackend = list.find((s) => s.session_id === this.session);
        const latestActive = list.find((s) => !s.archived);
        const targetSessionId = currentInBackend
          ? currentInBackend.session_id
          : !hadLocalTurns
            ? latestActive?.session_id ?? null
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
      // Follow-up turns resolve date & scope strictly from backend session memory / user wording.
      if (hasTurns) return {};
      const view = dashboard.lastPage === 'realtime' && dashboard.liveView ? dashboard.liveView : dashboard;
      return {
        page: dashboard.lastPage,
        district: view.focusDistrict || undefined,
        street: view.focusStreet || undefined,
        grid_id: view.selectedGridId || undefined,
        metric: view.metric,
      };
    },

    referenceResult(turnId: string, resultId: string) {
      const node = this.nodes[turnId];
      if (this.pending || this.pause || this.archived || !node || node.session !== this.session) return;
      const item = node.result.outputs.find(o => o.result_id === resultId);
      if (!item || !['ok','partial','empty'].includes(item.status)) return;
      this.focus = {turn_id: turnId, result_id: resultId};
    },

    selectOutput(id: string, key: string) {
      if (this.pending) {
        if (this.pending.outputs.some((o) => o.result_id === key)) this.pending.selectedOutputId = key;
        return;
      }
      if (!this.nodes[id]?.result.outputs?.some((o) => o.result_id === key)) return;
      this.setView(id, { selectedOutputId: key });
    },

    async executeTurn(
      req: ChatTurnRequest,
      displayQuestion: string,
      requestedDate: string,
      retryTurnId?: string,
    ): Promise<ChatTurnData | null> {
      if (req.session_id !== this.session || this.pending || this.archived || this.deleting.has(this.session)) return null;
      this.focus = null;
      ++switchSeq;
      this.hydrating = false;
      const controller = new AbortController();
      activeController = controller;
      this.stopped = false;
      this.failedRequest = undefined;
      this.failedTurnId = undefined;

      this.error = '';
      this.failedQuestion = '';
      this.pending = {
        question: displayQuestion,
        progress: [],
        outputs: [],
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
            if (ev.type === 'progress') {
              const {progress} = this.pending;
              const i = progress.findIndex(p => p.call_id === ev.progress.call_id);
              if (i < 0) progress.push(ev.progress);
              else if (progress[i].status === 'running') progress[i] = ev.progress;
            }
            if (ev.type === 'result' && ['ok', 'partial', 'empty'].includes(ev.output.status)) {
              const {outputs} = this.pending;
              const i = outputs.findIndex(o => o.result_id === ev.output.result_id);
              if (i < 0) outputs.push(ev.output);
              else outputs[i] = ev.output;
            }
          },
        });

        if (activeController !== controller || controller.signal.aborted || req.session_id !== this.session) return null;
        if (!result.turn_id || result.session_id !== req.session_id ||
            (this.pending.turnId && this.pending.turnId !== result.turn_id)) {
          throw new Error('问答响应标识不匹配，结果未保存。');
        }
        const resolvedId = result.turn_id;
        this.pause = pauseFor(result, displayQuestion, requestedDate, req.context);
        // A clarification can accompany a failed read or an already verified card.
        if (this.pause && !result.outputs.length && !this.nodes[resolvedId]) return result;

        const selected = this.pending.selectedOutputId;
        const primary = result.outputs.find(o => o.result_id === result.primary_result_id) ?? result.outputs[0];
        this.nodes[resolvedId] = {
          id: resolvedId,
          session: this.session,
          question: displayQuestion,
          result,
          date: primary?.link?.date ?? requestedDate,
          view: { selectedOutputId: result.outputs.some(o => o.result_id === selected) ? selected : primary?.result_id },
          favorite: this.nodes[resolvedId]?.favorite ?? false,
          time: formatNowTime(),
        };
        if (!this.order.includes(resolvedId)) {
          this.order.push(resolvedId);
        }
        this.activeId = resolvedId;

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
            turn_count: Math.max(currentTurns.length, (existing?.turn_count ?? 0) + (req.resume ? 0 : 1)),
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
        return result;
      } catch (err) {
        if (activeController === controller && !controller.signal.aborted) {
          this.retainVerifiedOutputs();
          this.failedRequest = req;
          // SESSION_BUSY can arrive before start while the original worker is
          // still committing. Keep the last known turn for the next lookup.
          this.failedTurnId = this.pending?.turnId ?? retryTurnId;
          this.error = (err as Error).message || '请求失败';
          const choice = req.resume ?? req.followup;
          this.failedQuestion = choice ? '' : req.message;
          if (this.error.startsWith('[IDEMPOTENCY_CONFLICT]') || this.error.startsWith('[INVALID_FOCUS]')) {
            this.failedQuestion = '';
            this.failedRequest = undefined;
            this.failedTurnId = undefined;
          } else if (this.error.startsWith('[SESSION_ARCHIVED]') || (choice && this.error.startsWith('[PAUSE_EXPIRED]'))) {
            if (choice) this.dismissPause(choice.turn_id);
            this.pause = null;
            this.failedQuestion = '';
            this.failedRequest = undefined;
            this.failedTurnId = undefined;
            void this.hydrateFromBackend({force: true});
          } else if (choice && this.pending?.turnId) {
            // A lost terminal event can hide a committed, single-use confirmation.
            // Refresh the authoritative session without automatically replaying it.
            void this.hydrateFromBackend({force: true});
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
      // Sending the restored draft is the same retry as clicking the button.
      if (!this.focus && q === this.failedQuestion && this.failedRequest?.session_id === this.session) {
        return this.retryFailed();
      }

      const requestedDate = this.date;
      const context = this.buildRequestContext();

      const req: ChatTurnRequest = {
        contract_version: 2,
        client_turn_id: newId(),
        ...(this.focus ? {focus_ref: {...this.focus}} : {}),
        session_id: this.session,
        message: q,
        context,
      };

      return this.executeTurn(req, q, requestedDate);
    },

    async resume(choice: { choiceId?: string; text?: string }): Promise<ChatTurnData | null> {
      if (!this.pause || this.pending || this.pause.cancelling) return null;

      const currentPause = this.pause;
      const selectedOption = currentPause.clarify.options.find((o) => o.id === choice.choiceId);
      const freeText = (choice.text ?? '').trim();
      const message = selectedOption?.label || freeText;
      if (!message || (!selectedOption && currentPause.clarify.allow_free_text === false)) return null;
      const date = currentPause.date || this.date;
      if (currentPause.followup) {
        if (!selectedOption) return null;
        return this.executeTurn({
          contract_version: 2,
          session_id: this.session,
          client_turn_id: newId(),
          message,
          followup: { turn_id: currentPause.turnId, choice_id: selectedOption.id },
        }, message, date);
      }
      const resumePayload: ChatResume = {
        turn_id: currentPause.turnId,
        ...(selectedOption ? {choice_id: selectedOption.id} : {text: freeText}),
      };
      const displayQuestion = currentPause.question || this.nodes[currentPause.turnId]?.question || message;

      const req: ChatTurnRequest = {
        contract_version: 2,
        session_id: this.session,
        message,
        context: currentPause.context ?? this.buildRequestContext(),
        resume: resumePayload,
      };

      return this.executeTurn(req, displayQuestion, date);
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
      this.focus = null;
      this.failedQuestion = '';
      this.session = node.session;
      this.activeId = node.id;
      this.date = node.date;
      this.error = '';
      this.persist();
    },

    focusTurn(id: string) {
      this.open(id);
    },

    async switchSession(sessionId: string, options?: { allowEmptyDraft?: boolean }): Promise<void> {
      if (this.pending || !sessionId || this.deleting.has(sessionId) || this.deleted.has(sessionId)) return;
      const seq = ++switchSeq;
      this.focus = null;
      this.stopped = false;
      const localList = getOrderedSessionTurns(
        { nodes: this.nodes, order: this.order, session: this.session },
        sessionId,
      );
      const before = viewSnapshot(localList);
      if (localList.length > 0) {
        const latest = localList[localList.length - 1];
        this.pause = null;
        this.session = sessionId;
        this.activeId = latest.id;
        this.date = latest.date;
        this.error = '';
        this.persist();
        if (isDemoStorage()) return;
      } else if (options?.allowEmptyDraft) {
        // Open browser-like draft tabs have no turns or server record yet.
        this.session = sessionId;
        this.activeId = '';
        this.pause = null;
        this.error = '';
        this.persist();
        return;
      }

      if (!isDemoStorage()) {
        this.hydrating = true;
        try {
          const detail = await getChatSession(sessionId);
          if (seq !== switchSeq || this.pending) return;
          if (detail?.session_id === sessionId && detail.turns?.length && !this.deleted.has(sessionId)) {
            this.pause = null;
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
      // Navigation and deletions are independent. Reconcile each confirmed ID even
      // if the user opened a different thread while the DELETE was in flight.
      const pending = this.deleting;
      if (this.pending || !sessionId || pending.has(sessionId) || this.deleted.has(sessionId)) return;
      pending.add(sessionId);
      try {
        if (!isDemoStorage()) await deleteChatSession(sessionId);
      } catch (err) {
        if (this.deleting === pending) this.error = (err as Error).message || '会话删除失败';
        return;
      } finally {
        pending.delete(sessionId);
      }
      if (this.deleting !== pending) return;
      this.deleted.add(sessionId);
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
        this.focus = null;
        this.pause = null;
        let fallbackId = '';
        for (let i = this.order.length - 1; i >= 0; i--) {
          const cand = this.nodes[this.order[i]];
          if (cand && !cand.result.archived && !pending.has(cand.session)) {
            fallbackId = cand.id;
            break;
          }
        }
        if (fallbackId && this.nodes[fallbackId]) {
          this.session = this.nodes[fallbackId].session;
          this.activeId = fallbackId;
          this.date = this.nodes[fallbackId].date;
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
      if (!node || node.result.archived) return;
      node.favorite = !node.favorite;
      this.persist();
      if (!isDemoStorage()) {
        void patchChatTurn(node.id, { favorite: node.favorite }).catch(() => {});
      }
    },

    startOver() {
      if (this.pending) return;
      ++switchSeq;
      this.focus = null;
      this.stopped = false;
      this.pause = null;
      this.session = newId();
      this.activeId = '';
      this.error = '';
      this.failedQuestion = '';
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
      if (!node.result.archived && !isDemoStorage()) {
        void patchChatTurn(node.id, { view: sanitizeViewForPatch(node.view) }).catch(() => {});
      }
    },

    updateTurnView(id: string, patch: TurnViewPatch) {
      const node = this.nodes[id];
      const key = selectedOutput(node)?.result_id;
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
      if (this.failedTurnId && !this.loadedDemo) {
        // The response could have been lost after the service committed this turn.
        const turnId = this.failedTurnId;
        const seq = switchSeq;
        try {
          const detail = await getChatSession(req.session_id);
          if (seq !== switchSeq || this.pending || this.session !== req.session_id || this.failedTurnId !== turnId) return null;
          if (detail && detail.session_id !== req.session_id) throw new Error('响应会话不匹配');
          const saved = detail?.turns.find(t => t.turn_id === turnId);
          if (detail && saved) {
            this.applyPersistedSession(detail, {activate:true});
            this.activeId = turnId;
            this.error = '';
            this.failedQuestion = '';
            this.failedRequest = undefined;
            this.failedTurnId = undefined;
            return saved.result;
          }
        } catch {
          if (seq === switchSeq) this.error = '无法确认上一轮保存状态，请在连接恢复后重试。';
          return null;
        }
      }
      const date = typeof req.context?.date === 'string' ? req.context.date : this.date;
      return this.executeTurn(req, req.message, date, this.failedTurnId);
    },

    retainVerifiedOutputs(stopped = false) {
      const pending = this.pending;
      const id = pending?.turnId;
      if (!pending || !id || (!stopped && !pending.outputs.length)) return;
      const outputs = pending.outputs;
      this.nodes[id] = {
        id, session: this.session, question: pending.question, interrupted: true,
        time: formatNowTime(), date: this.date, favorite: false,
        view: {selectedOutputId: pending.selectedOutputId},
        result: {
          contract_version: 2, session_id: this.session, turn_id: id,
          status: outputs.length ? 'partial' : 'cancelled', outputs,
          primary_result_id: outputs[0]?.result_id,
          answer: outputs.map(output => output.answer).join('\n') || '已停止本轮问答。',
          progress: pending.progress.filter(item => item.status !== 'running'),
          usage: null, unmet: [stopped ? '用户已停止本轮问答。' : '连接中断，尚未收到完整回答。'],
          follow_up_questions: [],
        },
      };
      if (!this.order.includes(id)) this.order.push(id);
      this.activeId = id;
      this.persist();
    },

    abortPending() {
      if (activeController) {
        this.retainVerifiedOutputs(true);
        this.pause = null;
        this.stopped = true;
        activeController.abort(new DOMException('已取消当前问答', 'AbortError'));
        activeController = null;
      }
      this.pending = null;
    },

    dismissPause(turnId: string) {
      const node = this.nodes[turnId];
      if (node) node.view = { ...node.view, dismissed: true };
      this.pause = null;
      this.persist();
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
        this.error = '';
        this.persist();
      } catch (err) {
        if (this.pause !== pause) return;
        this.error = (err as Error).message || '取消失败，请重试。';
        if (this.error.startsWith('[PAUSE_EXPIRED]')) {
          this.dismissPause(pause.turnId);
          void this.hydrateFromBackend({force: true});
        }
      } finally {
        pause.cancelling = false;
      }
    },
  },
});
