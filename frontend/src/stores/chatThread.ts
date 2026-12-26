import { defineStore } from 'pinia';
import { streamChatTurn } from '@/api/chat';
import { canMock } from '@/api/mode';
import type {
  ChartEncoding,
  ChartMark,
  ChatMode,
  ChatResume,
  ChatTurnData,
  ChatTurnRequest,
  ClarifyPayload,
  StageStep,
} from '@/api/models';
import { useDashboardStore } from './dashboard';

export type TurnViewPatch = {
  mark?: ChartMark;
  encoding?: Partial<ChartEncoding>;
  sort?: 'asc' | 'desc' | 'none';
  topN?: number;
  fault?: boolean;
};

export type TurnNode = {
  id: string;
  session: string;
  parentId: string | null;
  question: string;
  result: ChatTurnData;
  date: string;
  mode: ChatMode;
  favorite: boolean;
  time: string;
  view?: TurnViewPatch;
};

export type PendingTurn = {
  question: string;
  parentId: string | null;
  steps: StageStep[];
  partial?: Partial<ChatTurnData>;
};

export type PauseState = {
  turnId: string;
  clarify: ClarifyPayload;
};

type PauseContext = {
  question: string;
  parentId: string | null;
  date: string;
  mode: ChatMode;
};

type PersistedV2 = {
  nodes: Record<string, TurnNode>;
  order?: string[];
  session: string;
  activeId: string;
  mode?: ChatMode;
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
  mode: ChatMode;
  date: string;
  pending: PendingTurn | null;
  pause: PauseState | null;
  error: string;
  failedQuestion: string;
  preview: ChatTurnData | null;
  previewBusy: boolean;
  storageWarning: string;
  loadedDemo: boolean;
};

const MAX_RECENT_TURNS = 30;

function newId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return 'q-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8);
}

function formatNowTime(): string {
  return new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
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

  // Keep all ancestors of every retained node so tree lineage remains intact.
  for (const id of [...retained]) {
    const visited = new Set<string>([id]);
    let cur = nodes[id];
    while (cur?.parentId && nodes[cur.parentId] && !visited.has(cur.parentId)) {
      visited.add(cur.parentId);
      retained.add(cur.parentId);
      cur = nodes[cur.parentId];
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
  let mode: ChatMode = 'strict';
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
        mode = parsed.mode === 'explore' ? 'explore' : 'strict';
        date = parsed.date || fallbackDate;
      }
    } else {
      const rawLegacy = localStorage.getItem(legacy);
      if (rawLegacy) {
        const parsed = JSON.parse(rawLegacy) as LegacyPersisted | null;
        if (parsed && Array.isArray(parsed.turns)) {
          const prevBySession = new Map<string, string>();
          for (const item of parsed.turns) {
            if (!item?.result || !item?.question) continue;
            const id = item.id || newId();
            const sess = item.session || parsed.session || fallbackSession;
            const parentId = prevBySession.get(sess) ?? null;
            prevBySession.set(sess, id);
            nodes[id] = {
              id,
              session: sess,
              parentId,
              question: item.question,
              result: item.result,
              date: item.date || parsed.date || fallbackDate,
              mode: 'strict',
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
            JSON.stringify({ nodes, order, session, activeId, mode, date }),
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
    mode,
    date,
    pending: null,
    pause: null,
    error: '',
    failedQuestion: '',
    preview: null,
    previewBusy: false,
    storageWarning: '',
    loadedDemo: isDemoStorage(),
  };
}

// Track active request controllers & pause metadata outside Pinia serialized state.
let activeController: AbortController | null = null;
let userAborted = false;
let pauseContext: PauseContext | null = null;
let previewSeq = 0;

export const useChatThreadStore = defineStore('chatThread', {
  state: (): ChatThreadState => loadStateFromStorage(),

  getters: {
    activeNode(state): TurnNode | null {
      return state.activeId ? (state.nodes[state.activeId] ?? null) : null;
    },

    shown(state): ChatTurnData | null {
      const node = state.activeId ? state.nodes[state.activeId] : undefined;
      return node?.result ?? state.preview ?? null;
    },

    children(state): (id: string | null) => TurnNode[] {
      const orderIndex = new Map<string, number>();
      state.order.forEach((id, idx) => orderIndex.set(id, idx));

      return (id: string | null) => {
        const list = Object.values(state.nodes).filter((n) => {
          if (id === null) {
            return n.session === state.session && (!n.parentId || !state.nodes[n.parentId]);
          }
          return n.parentId === id;
        });
        return list.sort((a, b) => (orderIndex.get(a.id) ?? 0) - (orderIndex.get(b.id) ?? 0));
      };
    },

    tree(state): (sessionId?: string) => TurnNode[] {
      const orderIndex = new Map<string, number>();
      state.order.forEach((id, idx) => orderIndex.set(id, idx));

      return (sessionId?: string) => {
        const targetSession = sessionId ?? state.session;
        const sessionNodes = Object.values(state.nodes)
          .filter((n) => n.session === targetSession)
          .sort((a, b) => (orderIndex.get(a.id) ?? 0) - (orderIndex.get(b.id) ?? 0));

        const inSession = new Set(sessionNodes.map((n) => n.id));
        const byParent = new Map<string | null, TurnNode[]>();
        for (const node of sessionNodes) {
          const pKey = node.parentId && inSession.has(node.parentId) ? node.parentId : null;
          const bucket = byParent.get(pKey) ?? [];
          bucket.push(node);
          byParent.set(pKey, bucket);
        }

        const result: TurnNode[] = [];
        const visited = new Set<string>();
        const visit = (node: TurnNode) => {
          if (visited.has(node.id)) return;
          visited.add(node.id);
          result.push(node);
          for (const child of byParent.get(node.id) ?? []) {
            visit(child);
          }
        };

        for (const root of byParent.get(null) ?? []) {
          visit(root);
        }
        for (const node of sessionNodes) {
          visit(node);
        }
        return result;
      };
    },

    path(state): (targetId?: string) => TurnNode[] {
      return (targetId?: string) => {
        let curId: string | null = targetId ?? state.activeId;
        const out: TurnNode[] = [];
        const visited = new Set<string>();
        while (curId && state.nodes[curId] && !visited.has(curId)) {
          visited.add(curId);
          const node: TurnNode = state.nodes[curId];
          out.unshift(node);
          curId = node.parentId;
        }
        return out;
      };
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
            mode: this.mode,
            date: this.date,
          } satisfies PersistedV2),
        );
        this.storageWarning = '';
      } catch {
        this.storageWarning = '当前浏览器无法保存记录';
      }
    },

    syncModeStorage() {
      this.abortPending();
      pauseContext = null;
      const loaded = loadStateFromStorage();
      this.nodes = loaded.nodes;
      this.order = loaded.order;
      this.session = loaded.session;
      this.activeId = loaded.activeId;
      this.mode = loaded.mode;
      this.date = loaded.date;
      this.pending = null;
      this.pause = null;
      this.error = '';
      this.failedQuestion = '';
      this.preview = null;
      this.previewBusy = false;
      this.storageWarning = '';
      this.loadedDemo = loaded.loadedDemo;
    },

    syncModeStorageIfNeeded() {
      if (this.loadedDemo !== isDemoStorage()) {
        this.syncModeStorage();
      }
    },

    setDate(date: string) {
      this.date = date;
      this.persist();
    },

    setMode(mode: ChatMode) {
      this.mode = mode;
      this.persist();
    },

    buildRequestContext(parentId: string | null) {
      const dashboard = useDashboardStore();
      const parentLink = parentId ? this.nodes[parentId]?.result.link : null;
      return {
        page: parentLink?.page || dashboard.lastPage,
        date: this.date,
        slot: parentLink?.slot ?? dashboard.slot,
        district: parentLink ? parentLink.focus : dashboard.focusDistrict || undefined,
        street: parentLink ? parentLink.street : dashboard.focusStreet || undefined,
        grid_id: parentLink ? parentLink.grid_id : dashboard.selectedGridId || undefined,
        metric: parentLink?.metric || dashboard.metric,
      };
    },

    async executeTurn(
      req: ChatTurnRequest,
      displayQuestion: string,
      effectiveParentId: string | null,
      requestedDate: string,
      requestedMode: ChatMode,
    ): Promise<ChatTurnData | null> {
      const controller = new AbortController();
      activeController = controller;
      userAborted = false;

      let startTurnId = '';
      this.error = '';
      this.failedQuestion = '';
      this.pending = {
        question: displayQuestion,
        parentId: effectiveParentId,
        steps: [],
      };

      try {
        const result = await streamChatTurn(req, {
          signal: controller.signal,
          onEvent: (ev) => {
            if (!this.pending) return;
            if (ev.type === 'start') {
              startTurnId = ev.turn_id;
              return;
            }
            if (ev.type === 'step') {
              const stepObj: StageStep = {
                stage: ev.stage,
                status: ev.status,
                elapsed_ms: ev.elapsed_ms,
                detail: ev.detail,
              };
              const idx = this.pending.steps.findIndex((s) => s.stage === ev.stage);
              if (idx >= 0) {
                this.pending.steps[idx] = stepObj;
              } else {
                this.pending.steps.push(stepObj);
              }
              return;
            }
            if (ev.type === 'partial') {
              this.pending.partial = {
                ...this.pending.partial,
                table: ev.table !== undefined ? ev.table : this.pending.partial?.table,
                chart_spec: ev.chart_spec !== undefined ? ev.chart_spec : this.pending.partial?.chart_spec,
                answer: ev.answer !== undefined ? ev.answer : this.pending.partial?.answer,
              };
            }
          },
        });

        const resolvedId = result.turn_id || startTurnId || newId();

        if (result.status === 'clarify' && result.clarify) {
          this.pause = {
            turnId: resolvedId,
            clarify: result.clarify,
          };
          pauseContext = {
            question: displayQuestion,
            parentId: effectiveParentId,
            date: requestedDate,
            mode: requestedMode,
          };
          return result;
        }

        const mergedSteps = result.steps?.length ? result.steps : [...(this.pending?.steps ?? [])];
        const finalResult: ChatTurnData = {
          ...result,
          turn_id: resolvedId,
          session_id: result.session_id || this.session,
          parent_turn_id: result.parent_turn_id ?? effectiveParentId,
          steps: mergedSteps,
        };

        this.nodes[resolvedId] = {
          id: resolvedId,
          session: this.session,
          parentId: effectiveParentId,
          question: displayQuestion,
          result: finalResult,
          date: requestedDate,
          mode: requestedMode,
          favorite: false,
          time: formatNowTime(),
        };
        if (!this.order.includes(resolvedId)) {
          this.order.push(resolvedId);
        }
        this.activeId = resolvedId;
        this.preview = null;
        useDashboardStore().lastQuestion = displayQuestion;
        this.persist();
        return finalResult;
      } catch (err) {
        if (!userAborted) {
          this.error = (err as Error).message || '请求失败';
          this.failedQuestion = req.message;
        }
        return null;
      } finally {
        if (activeController === controller) {
          activeController = null;
        }
        this.pending = null;
      }
    },

    async ask(text: string, parentId?: string | null): Promise<ChatTurnData | null> {
      const q = text.trim();
      if (!q || this.pending || this.pause) return null;

      const effectiveParentId = parentId !== undefined ? parentId : this.activeId || null;
      const requestedDate = this.date;
      const requestedMode = this.mode;
      const context = this.buildRequestContext(effectiveParentId);

      const req: ChatTurnRequest = {
        session_id: this.session,
        message: q,
        context,
        parent_turn_id: effectiveParentId,
        mode: requestedMode,
      };

      return this.executeTurn(req, q, effectiveParentId, requestedDate, requestedMode);
    },

    async resume(choice: { choiceId?: string; text?: string }): Promise<ChatTurnData | null> {
      if (!this.pause || this.pending) return null;

      const currentPause = this.pause;
      const ctx = pauseContext ?? {
        question: '',
        parentId: this.activeId || null,
        date: this.date,
        mode: this.mode,
      };

      const selectedOption = currentPause.clarify.options.find((o) => o.id === choice.choiceId);
      const freeText = (choice.text ?? '').trim();
      const message = freeText || selectedOption?.label || '按默认继续';

      const resumePayload: ChatResume = {
        turn_id: currentPause.turnId,
        choice_id: choice.choiceId ?? null,
        text: freeText || selectedOption?.label || null,
      };

      this.pause = null;
      pauseContext = null;

      const displayQuestion =
        ctx.question && message !== '按默认继续'
          ? `${ctx.question} · ${message}`
          : ctx.question || message;

      const req: ChatTurnRequest = {
        session_id: this.session,
        message,
        context: this.buildRequestContext(ctx.parentId),
        parent_turn_id: ctx.parentId,
        mode: ctx.mode,
        resume: resumePayload,
      };

      return this.executeTurn(req, displayQuestion, ctx.parentId, ctx.date, ctx.mode);
    },

    fork(id: string) {
      if (this.pending || this.pause) return;
      const node = this.nodes[id];
      if (!node) return;
      this.session = node.session;
      this.activeId = node.id;
      this.date = node.date;
      this.error = '';
      this.persist();
    },

    open(id: string) {
      if (this.pending) return;
      const node = this.nodes[id];
      if (!node) return;
      this.pause = null;
      pauseContext = null;
      this.session = node.session;
      this.activeId = node.id;
      this.date = node.date;
      this.error = '';
      this.persist();
    },

    toggleFavorite(id?: string) {
      const targetId = id ?? this.activeId;
      const node = targetId ? this.nodes[targetId] : undefined;
      if (!node) return;
      node.favorite = !node.favorite;
      this.persist();
    },

    startOver() {
      if (this.pending) return;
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
    },

    async reaskInExplore(): Promise<ChatTurnData | null> {
      if (this.pending || this.pause) return null;
      const target = this.activeNode;
      this.mode = 'explore';
      if (target) {
        return this.ask(target.question, target.parentId);
      }
      if (this.failedQuestion) {
        return this.ask(this.failedQuestion);
      }
      this.persist();
      return null;
    },

    async retryFailed(): Promise<ChatTurnData | null> {
      if (!this.failedQuestion || this.pending || this.pause) return null;
      return this.ask(this.failedQuestion);
    },

    abortPending() {
      if (activeController) {
        userAborted = true;
        activeController.abort(new DOMException('已取消当前问答', 'AbortError'));
        activeController = null;
      }
      this.pending = null;
    },

    cancelPause() {
      this.pause = null;
      pauseContext = null;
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
