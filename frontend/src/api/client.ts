/**
 * Unified REST API client aligned with 开发与协作指南.md v1.2 §3 & §10.2 (Owned by Role A).
 * Configures `/api/v1` base path once; v1 realtime refresh uses polling (no SSE required).
 */

export type StreamState = 'waiting' | 'running' | 'review' | 'stale' | 'completed';
export type MetaStatus = 'ok' | 'partial' | 'unavailable' | 'stale';
export type MetaMode = 'real' | 'replay' | 'mock' | 'placeholder';
export type QualityFlag = 'ok' | 'partial' | 'missing' | 'undefined';

export interface ApiMeta {
  request_id: string;
  status: MetaStatus;
  source: string;
  mode: MetaMode;
  data_time: string | null;
  generated_at: string;
  stale: boolean;
  stream_state?: StreamState | null;
  run_id?: string | null;
  batch_id?: string | null;
  experiment?: 'rolling' | 'blind' | null;
  placeholder: boolean;
}

export interface ApiEnvelope<T> {
  meta: ApiMeta;
  data: T;
}

export interface ApiErrorDetail {
  code: string;
  message: string;
  request_id: string;
  retryable: boolean;
}

export interface ApiErrorEnvelope {
  error: ApiErrorDetail;
}

export type ApiRequestOptions = {
  timeoutMs?: number;
  signal?: AbortSignal;
};

export type ApiPostOptions = ApiRequestOptions;

export const API_V1_BASE = '/api/v1';

export function buildApiPath(path: string): string {
  if (path.startsWith(API_V1_BASE)) {
    return path;
  }
  return `${API_V1_BASE}${path.startsWith('/') ? path : `/${path}`}`;
}

export async function parseErrorMessage(resp: Response, fullPath: string): Promise<string> {
  const err = (await resp.json().catch(() => null)) as ApiErrorEnvelope | null;
  if (err?.error?.message) {
    return `[${err.error.code}] ${err.error.message}`;
  }
  if (resp.status >= 500) return '后端暂不可用，请检查服务连接或切换本地演示';
  return `HTTP ${resp.status} for ${fullPath}`;
}

function toAbortError(reason?: unknown): Error {
  if (reason instanceof Error) return reason;
  return new DOMException('The operation was aborted.', 'AbortError');
}

function createAbortHandle(timeoutMs: number, externalSignal?: AbortSignal) {
  if (externalSignal?.aborted) {
    throw toAbortError(externalSignal.reason);
  }
  const controller = new AbortController();
  const onExternalAbort = () => controller.abort(externalSignal?.reason);
  if (externalSignal) {
    externalSignal.addEventListener('abort', onExternalAbort, { once: true });
  }
  const timer = setTimeout(() => {
    controller.abort(new DOMException('The operation timed out.', 'TimeoutError'));
  }, timeoutMs);

  return {
    signal: controller.signal,
    cleanup() {
      clearTimeout(timer);
      externalSignal?.removeEventListener('abort', onExternalAbort);
    },
  };
}

export async function apiGet<T>(
  path: string,
  params?: Record<string, string | number | undefined | null>,
  options?: ApiRequestOptions,
): Promise<ApiEnvelope<T>> {
  const fullPath = buildApiPath(path);
  const url = new URL(fullPath, window.location.origin);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== null && value !== '') {
        url.searchParams.set(key, String(value));
      }
    }
  }
  const handle = createAbortHandle(options?.timeoutMs ?? 15000, options?.signal);
  try {
    const resp = await fetch(url.toString(), { method: 'GET', signal: handle.signal });
    if (!resp.ok) {
      throw new Error(await parseErrorMessage(resp, fullPath));
    }
    return (await resp.json()) as ApiEnvelope<T>;
  } finally {
    handle.cleanup();
  }
}

export async function apiPost<T>(
  path: string,
  body: unknown,
  options?: ApiPostOptions,
): Promise<ApiEnvelope<T>> {
  const fullPath = buildApiPath(path);
  const handle = createAbortHandle(options?.timeoutMs ?? 20000, options?.signal);

  try {
    const resp = await fetch(fullPath, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: handle.signal,
    });
    if (!resp.ok) {
      throw new Error(await parseErrorMessage(resp, fullPath));
    }
    return (await resp.json()) as ApiEnvelope<T>;
  } finally {
    handle.cleanup();
  }
}

export async function apiPut<T>(
  path: string,
  body: unknown,
  params?: Record<string, string | number | undefined | null>,
  options?: ApiRequestOptions,
): Promise<ApiEnvelope<T>> {
  const fullPath = buildApiPath(path);
  const url = new URL(fullPath, window.location.origin);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== null && value !== '') {
        url.searchParams.set(key, String(value));
      }
    }
  }
  const handle = createAbortHandle(options?.timeoutMs ?? 20000, options?.signal);
  try {
    const resp = await fetch(url.toString(), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: handle.signal,
    });
    if (!resp.ok) {
      throw new Error(await parseErrorMessage(resp, fullPath));
    }
    return (await resp.json()) as ApiEnvelope<T>;
  } finally {
    handle.cleanup();
  }
}
