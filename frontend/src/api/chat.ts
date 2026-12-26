import { useDashboardStore } from '@/stores/dashboard';
import { buildApiPath, parseErrorMessage, type ApiEnvelope } from './client';
import { canMock } from './mode';
import type { ChatStreamEvent, ChatTurnData, ChatTurnRequest } from './models';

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
  const onEvent = callbacks.onEvent ?? (() => {});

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

    if (!resp.ok) {
      throw new Error(await parseErrorMessage(resp, fullPath));
    }

    const contentType = (resp.headers.get('content-type') || '').toLowerCase();
    if (contentType.includes('application/json')) {
      const envelope = (await resp.json()) as ApiEnvelope<ChatTurnData>;
      onEvent({ type: 'final', meta: envelope.meta, data: envelope.data });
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
