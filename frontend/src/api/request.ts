import { apiGet, apiPost, apiPut, type ApiEnvelope, type ApiRequestOptions } from './client';
import { useDashboardStore } from '@/stores/dashboard';
import { canMock } from './mode';

export type Query = Record<string, number | string | undefined | null>;
export { canMock };

function toAbortError(reason?: unknown): Error {
  if (reason instanceof Error) return reason;
  return new DOMException('The operation was aborted.', 'AbortError');
}

export async function request<T>(
  path: string,
  params: Query = {},
  method: 'GET' | 'POST' | 'PUT' = 'GET',
  body?: unknown,
  options?: ApiRequestOptions,
): Promise<ApiEnvelope<T>> {
  if (options?.signal?.aborted) {
    throw toAbortError(options.signal.reason);
  }
  if (canMock && useDashboardStore().usingMock) {
    const { fixture } = await import('@/mocks');
    if (options?.signal?.aborted) {
      throw toAbortError(options.signal.reason);
    }
    return fixture<T>(method, path, params, body);
  }
  if (method === 'POST') return apiPost<T>(path, body, options);
  if (method === 'PUT') return apiPut<T>(path, body, params, options);
  return apiGet<T>(path, params, options);
}
