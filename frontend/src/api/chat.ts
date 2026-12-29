import { useDashboardStore } from '@/stores/dashboard';
import { buildApiPath, parseErrorMessage, type ApiEnvelope } from './client';
import { canMock } from './mode';
import type {
  ChatStreamEvent,
  ChatTurnData,
  ChatTurnRequest,
  PersistedSessionDetail,
  PersistedSessionSummary,
  PersistedTurnRecord,
  PersistedTurnView,
} from './models';

export type StreamChatCallbacks = {
  onEvent?: (ev: ChatStreamEvent) => void;
  signal?: AbortSignal;
  watchdogMs?: number;
  totalTimeoutMs?: number;
};

export type ParseNdjsonOptions = {
  signal?: AbortSignal;
  watchdogMs?: number;
  totalTimeoutMs?: number;
};

const DEFAULT_WATCHDOG_MS = 30_000;
const DEFAULT_TOTAL_TIMEOUT_MS = 120_000;

function toAbortError(reason?: unknown): Error {
  if (reason instanceof Error) return reason;
  return new DOMException('请求已取消', 'AbortError');
}

export async function parseNdjsonStream(
  body: ReadableStream<Uint8Array>,
  onEvent: (ev: ChatStreamEvent) => void = () => {},
  options: ParseNdjsonOptions = {},
): Promise<ChatTurnData> {
  const watchdogMs = options.watchdogMs ?? DEFAULT_WATCHDOG_MS;
  const totalTimeoutMs = options.totalTimeoutMs ?? DEFAULT_TOTAL_TIMEOUT_MS;
  const signal = options.signal;

  if (signal?.aborted) {
    throw toAbortError(signal.reason);
  }

  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');

  let buffer = '';
  let terminalSeen = false;
  let finalData: ChatTurnData | null = null;
  let terminalError: Error | null = null;

  let watchdogTimer: ReturnType<typeof setTimeout> | undefined;
  let totalTimer: ReturnType<typeof setTimeout> | undefined;
  let failedError: Error | null = null;
  let rejectAbort: ((err: Error) => void) | null = null;

  const abortPromise = new Promise<never>((_, reject) => {
    rejectAbort = reject;
  });
  // Prevent unhandled rejection warning if failure fires between loop ticks.
  abortPromise.catch(() => {});

  const triggerFailure = (err: Error) => {
    if (failedError) return;
    failedError = err;
    void reader.cancel(err).catch(() => {});
    rejectAbort?.(err);
  };

  const resetWatchdog = () => {
    if (watchdogTimer !== undefined) clearTimeout(watchdogTimer);
    watchdogTimer = setTimeout(() => {
      triggerFailure(new Error(`流式响应超时（${Math.round(watchdogMs / 1000)} 秒未收到数据）`));
    }, watchdogMs);
  };

  const onExternalAbort = () => triggerFailure(toAbortError(signal?.reason));
  if (signal) {
    signal.addEventListener('abort', onExternalAbort, { once: true });
  }

  totalTimer = setTimeout(() => {
    triggerFailure(new Error(`问答总耗时超过 ${Math.round(totalTimeoutMs / 1000)} 秒上限`));
  }, totalTimeoutMs);

  const processLine = (rawLine: string) => {
    const line = rawLine.replace(/\r$/, '').trim();
    if (!line) return;

    resetWatchdog();

    let ev: ChatStreamEvent;
    try {
      ev = JSON.parse(line) as ChatStreamEvent;
    } catch {
      throw new Error('流式响应 JSON 解析失败');
    }

    if (!ev || typeof ev !== 'object' || typeof (ev as { type?: unknown }).type !== 'string') {
      throw new Error('流式响应事件格式无效');
    }
    if (terminalSeen && ev.type !== 'final' && ev.type !== 'error') return;

    if (ev.type === 'final') {
      if (terminalSeen) {
        throw new Error('流式响应包含多个终止事件');
      }
      terminalSeen = true;
      finalData = ev.data;
      onEvent(ev);
      return;
    }

    if (ev.type === 'error') {
      if (terminalSeen) {
        throw new Error('流式响应包含多个终止事件');
      }
      terminalSeen = true;
      onEvent(ev);
      const msg = ev.error?.message
        ? ev.error.code
          ? `[${ev.error.code}] ${ev.error.message}`
          : ev.error.message
        : '问答执行失败';
      terminalError = new Error(msg);
      return;
    }

    onEvent(ev);
  };

  resetWatchdog();

  try {
    while (true) {
      if (failedError) throw failedError;
      const { value, done } = await Promise.race([reader.read(), abortPromise]);
      if (done) break;
      if (value) {
        buffer += decoder.decode(value, { stream: true });
        let nlIdx = buffer.indexOf('\n');
        while (nlIdx !== -1) {
          const line = buffer.slice(0, nlIdx);
          buffer = buffer.slice(nlIdx + 1);
          processLine(line);
          nlIdx = buffer.indexOf('\n');
        }
      }
    }

    buffer += decoder.decode();
    if (buffer.trim()) {
      processLine(buffer);
      buffer = '';
    }

    if (terminalError) {
      throw terminalError;
    }
    if (!finalData) {
      throw new Error('流式响应提前结束，未收到完整结果');
    }
    return finalData;
  } catch (error) {
    // An invalid stream must stop the server task as well as the UI reader.
    void reader.cancel(error).catch(() => {});
    throw error;
  } finally {
    if (watchdogTimer !== undefined) clearTimeout(watchdogTimer);
    if (totalTimer !== undefined) clearTimeout(totalTimer);
    signal?.removeEventListener('abort', onExternalAbort);
    try {
      reader.releaseLock();
    } catch {
      // ignore if already released/cancelled
    }
  }
}

export async function streamChatTurn(
  req: ChatTurnRequest,
  callbacks: StreamChatCallbacks = {},
): Promise<ChatTurnData> {
  // The server assigns both IDs. Bind every event to this fetch and its first start.
  let responseId: string | null = null;
  let start: Extract<ChatStreamEvent, { type: 'start' }> | undefined;
  const checkIdentity = (matches: boolean) => {
    if (!matches) throw new Error('问答响应标识不匹配，已停止接收。');
  };
  const onEvent = (ev: ChatStreamEvent, json = false) => {
    if (callbacks.signal?.aborted) throw toAbortError(callbacks.signal.reason);
    if (ev.type === 'start') {
      checkIdentity(!start && !!ev.request_id && !!ev.turn_id && ev.session_id === req.session_id &&
        (!responseId || responseId === ev.request_id) &&
        (!req.resume || req.resume.turn_id === ev.turn_id));
      start = ev;
    } else if (!json && ev.type !== 'error' && ev.type !== 'heartbeat') {
      checkIdentity(!!start &&
        (!('request_id' in ev) || ev.request_id === start.request_id) &&
        (!('session_id' in ev) || ev.session_id === start.session_id) &&
        (!('turn_id' in ev) || ev.turn_id === start.turn_id));
    }
    if (ev.type === 'final') {
      checkIdentity(ev.data?.session_id === req.session_id && !!ev.data.turn_id &&
        (!responseId || responseId === ev.meta?.request_id) &&
        (!req.resume || ev.data.turn_id === req.resume.turn_id) &&
        (json || (ev.meta?.request_id === start?.request_id && ev.data.turn_id === start?.turn_id)));
    }
    callbacks.onEvent?.(ev);
  };

  if (canMock && useDashboardStore().mockEnabled) {
    const { streamMockChatTurn } = await import('@/mocks/chatStream');
    return streamMockChatTurn(req, { onEvent, signal: callbacks.signal });
  }

  const fullPath = buildApiPath('/chat/turn');
  const watchdogMs = callbacks.watchdogMs ?? DEFAULT_WATCHDOG_MS;
  const totalTimeoutMs = callbacks.totalTimeoutMs ?? DEFAULT_TOTAL_TIMEOUT_MS;
  const deadline = Date.now() + totalTimeoutMs;

  const controller = new AbortController();
  const externalSignal = callbacks.signal;
  const onExternalAbort = () => controller.abort(externalSignal?.reason);

  if (externalSignal) {
    if (externalSignal.aborted) {
      throw toAbortError(externalSignal.reason);
    }
    externalSignal.addEventListener('abort', onExternalAbort, { once: true });
  }

  const headerWatchdog = setTimeout(() => {
    controller.abort(new Error(`响应超时（${Math.round(watchdogMs / 1000)} 秒未收到响应）`));
  }, watchdogMs);

  const totalTimer = setTimeout(() => {
    controller.abort(new Error(`问答总耗时超过 ${Math.round(totalTimeoutMs / 1000)} 秒上限`));
  }, totalTimeoutMs);

  try {
    const resp = await fetch(fullPath, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/x-ndjson',
      },
      body: JSON.stringify(req),
      signal: controller.signal,
    });

    clearTimeout(headerWatchdog);
    responseId = resp.headers.get('X-Request-Id');

    if (!resp.ok) {
      throw new Error(await parseErrorMessage(resp, fullPath));
    }

    const contentType = (resp.headers.get('content-type') || '').toLowerCase();
    if (contentType.includes('application/json')) {
      const envelope = (await resp.json()) as ApiEnvelope<ChatTurnData>;
      if (controller.signal.aborted) throw toAbortError(controller.signal.reason);
      onEvent({ type: 'final', meta: envelope.meta, data: envelope.data }, true);
      return envelope.data;
    }

    if (!resp.body) {
      throw new Error('流式响应体为空');
    }

    const remainingMs = Math.max(1, deadline - Date.now());
    return await parseNdjsonStream(resp.body, onEvent, {
      signal: controller.signal,
      watchdogMs,
      totalTimeoutMs: remainingMs,
    });
  } finally {
    clearTimeout(headerWatchdog);
    clearTimeout(totalTimer);
    externalSignal?.removeEventListener('abort', onExternalAbort);
  }
}

export type PatchChatTurnPayload = {
  cancel_pause?: boolean;
  session_id?: string;
  view?: PersistedTurnView;
  favorite?: boolean;
};

function isMockModeActive(): boolean {
  return canMock && useDashboardStore().mockEnabled;
}

export async function listChatSessions(limit = 50): Promise<PersistedSessionSummary[]> {
  if (isMockModeActive()) {
    return [];
  }
  const basePath = buildApiPath('/chat/sessions');
  const fullPath = limit > 0 ? `${basePath}?limit=${encodeURIComponent(String(limit))}` : basePath;
  const resp = await fetch(fullPath, {
    method: 'GET',
    headers: { Accept: 'application/json' },
  });
  if (!resp.ok) {
    throw new Error(await parseErrorMessage(resp, fullPath));
  }
  const payload = (await resp.json().catch(() => null)) as {
    data?: { sessions?: PersistedSessionSummary[] };
  } | null;
  return Array.isArray(payload?.data?.sessions) ? payload.data.sessions : [];
}

export async function getChatSession(sessionId: string): Promise<PersistedSessionDetail | null> {
  if (isMockModeActive() || !sessionId) {
    return null;
  }
  const fullPath = buildApiPath(`/chat/sessions/${encodeURIComponent(sessionId)}`);
  const resp = await fetch(fullPath, {
    method: 'GET',
    headers: { Accept: 'application/json' },
  });
  if (resp.status === 404) {
    return null;
  }
  if (!resp.ok) {
    throw new Error(await parseErrorMessage(resp, fullPath));
  }
  const payload = (await resp.json().catch(() => null)) as {
    data?: { session?: PersistedSessionDetail };
  } | null;
  return payload?.data?.session ?? null;
}

export async function deleteChatSession(sessionId: string): Promise<boolean> {
  if (isMockModeActive() || !sessionId) {
    return false;
  }
  const fullPath = buildApiPath(`/chat/sessions/${encodeURIComponent(sessionId)}`);
  const resp = await fetch(fullPath, {
    method: 'DELETE',
    headers: { Accept: 'application/json' },
  });
  if (resp.status === 404) {
    return false;
  }
  if (!resp.ok) {
    throw new Error(await parseErrorMessage(resp, fullPath));
  }
  const payload = (await resp.json().catch(() => null)) as {
    data?: { deleted?: boolean };
  } | null;
  return Boolean(payload?.data?.deleted ?? true);
}

export async function patchChatTurn(
  turnId: string,
  patch: PatchChatTurnPayload,
): Promise<PersistedTurnRecord | null> {
  if (isMockModeActive() || !turnId) {
    return null;
  }
  const fullPath = buildApiPath(`/chat/turns/${encodeURIComponent(turnId)}`);
  const resp = await fetch(fullPath, {
    method: 'PATCH',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
    },
    body: JSON.stringify(patch),
  });
  if (resp.status === 404) {
    return null;
  }
  if (!resp.ok) {
    throw new Error(await parseErrorMessage(resp, fullPath));
  }
  const payload = (await resp.json().catch(() => null)) as {
    data?: { turn?: PersistedTurnRecord };
  } | null;
  return payload?.data?.turn ?? null;
}
