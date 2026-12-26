import { apiGet, apiPost, apiPut, type ApiEnvelope } from './client';
import { useDashboardStore } from '@/stores/dashboard';
export type Query = Record<string, number | string | undefined | null>;
import { canMock } from './mode';
export { canMock };
export async function request<T>(
  path: string,
  params: Query = {},
  method: 'GET' | 'POST' | 'PUT' = 'GET',
  body?: unknown,
): Promise<ApiEnvelope<T>> {
  if (canMock && useDashboardStore().mockEnabled) {
    const { fixture } = await import('@/mocks');
    return fixture<T>(method, path, params, body);
  }
  if (method === 'POST') return apiPost<T>(path, body);
  if (method === 'PUT') return apiPut<T>(path, body, params);
  return apiGet<T>(path, params);
}
