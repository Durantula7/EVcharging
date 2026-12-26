/**
 * Unified REST & SSE API client for P1~P4 (Owned by Role A).
 * Contract reference: docs/api-contract.md
 */

export interface ApiMeta {
  data_time: string;
  source: string;
  placeholder: boolean;
}

export interface ApiEnvelope<T> {
  meta: ApiMeta;
  data: T;
}

export interface ApiErrorBody {
  code: string;
  message: string;
  detail?: unknown;
}

const API_BASE = '';

export async function apiGet<T>(
  path: string,
  params?: Record<string, string | number | undefined | null>,
): Promise<ApiEnvelope<T>> {
  const url = new URL(`${API_BASE}${path}`, window.location.origin);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== null && value !== '') {
        url.searchParams.set(key, String(value));
      }
    }
  }
  const resp = await fetch(url.toString(), { method: 'GET' });
  if (!resp.ok) {
    const err = (await resp.json().catch(() => null)) as ApiErrorBody | null;
    throw new Error(err?.message ?? `HTTP ${resp.status} for ${path}`);
  }
  return (await resp.json()) as ApiEnvelope<T>;
}

export async function apiPost<T>(path: string, body: unknown): Promise<ApiEnvelope<T>> {
  const resp = await fetch(`${API_BASE}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!resp.ok) {
    const err = (await resp.json().catch(() => null)) as ApiErrorBody | null;
    throw new Error(err?.message ?? `HTTP ${resp.status} for ${path}`);
  }
  return (await resp.json()) as ApiEnvelope<T>;
}

export function createRealtimeEventSource(): EventSource {
  return new EventSource(`${API_BASE}/api/realtime/stream`);
}
