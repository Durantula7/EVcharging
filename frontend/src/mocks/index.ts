/**
 * Explicit development mock helpers (`mode: 'mock'`).
 * Per 开发与协作指南.md §2/§4, mock data must be switchable and never disguised as real results.
 */

import type { ApiMeta } from '@/api/client';

export function buildMockMeta(source: string, extra?: Partial<ApiMeta>): ApiMeta {
  const now = new Date().toISOString();
  return {
    request_id: 'req_dev_mock',
    status: 'ok',
    source: `mock.${source}`,
    mode: 'mock',
    data_time: '2026-09-07T17:45:00+08:00',
    generated_at: now,
    stale: false,
    placeholder: false,
    ...extra,
  };
}
