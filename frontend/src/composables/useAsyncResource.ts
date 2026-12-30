import { ref, shallowRef, watch, type Ref, type ShallowRef } from 'vue';
import { request, type Query } from '@/api/request';
import type { ApiEnvelope, ApiMeta } from '@/api/client';

export interface AsyncResourceRequest {
  path: string;
  params?: Query;
  method?: 'GET' | 'POST' | 'PUT';
  body?: unknown;
}

export interface UseAsyncResourceOptions<T> {
  immediate?: boolean;
  keepPrevious?: boolean;
  passSignal?: boolean;
  enabled?: Ref<boolean>;
  validate?: (res: ApiEnvelope<T>) => void;
}

export interface AsyncResourceState<T> {
  data: ShallowRef<T | null>;
  meta: ShallowRef<ApiMeta | undefined>;
  pending: Ref<boolean>;
  error: Ref<string>;
  retry: () => void;
}

function isAbortError(cause: unknown): boolean {
  if (!cause || typeof cause !== 'object') return false;
  const err = cause as { name?: string; code?: string };
  return err.name === 'AbortError' || err.code === 'ABORT_ERR';
}

function serializeRequest(req: AsyncResourceRequest | null | undefined): string {
  if (!req) return '';
  const params = req.params
    ? Object.entries(req.params)
        .filter(([, v]) => v !== undefined && v !== null)
        .sort(([a], [b]) => a.localeCompare(b))
    : [];
  return `${req.method ?? 'GET'}|${req.path}|${JSON.stringify(params)}|${req.body === undefined ? '' : JSON.stringify(req.body)}`;
}

export function useAsyncResource<T>(
  source: () => AsyncResourceRequest | null | undefined,
  options: UseAsyncResourceOptions<T> = {},
): AsyncResourceState<T> {
  const data = shallowRef<T | null>(null);
  const meta = shallowRef<ApiMeta | undefined>(undefined);
  const pending = ref(false);
  const error = ref('');
  const attempts = ref(0);

  const keepPrevious = options.keepPrevious ?? false;
  const passSignal = options.passSignal ?? true;
  const enabled = options.enabled;
  let lastCompletedKey: string | null = null;
  let lastAttempt = -1;

  watch(
    [source, attempts, () => (enabled ? enabled.value : true)],
    async ([req, attempt, isEnabled], _, onCleanup) => {
      if (!isEnabled) {
        return;
      }

      const reqKey = serializeRequest(req);
      if (req && reqKey === lastCompletedKey && attempt === lastAttempt && !error.value) {
        pending.value = false;
        return;
      }

      let obsolete = false;
      const controller = new AbortController();
      onCleanup(() => {
        obsolete = true;
        controller.abort();
      });

      error.value = '';
      if (!req) {
        lastCompletedKey = null;
        if (!keepPrevious) {
          data.value = null;
          meta.value = undefined;
        }
        pending.value = false;
        return;
      }

      if (!keepPrevious) {
        // A → B → A while B is still loading must re-fetch the cleared A.
        lastCompletedKey = null;
        data.value = null;
        meta.value = undefined;
      }
      pending.value = true;

      try {
        const response = passSignal
          ? await request<T>(req.path, req.params, req.method, req.body, {
              signal: controller.signal,
            })
          : req.method && req.method !== 'GET'
            ? await request<T>(req.path, req.params, req.method, req.body)
            : await request<T>(req.path, req.params);

        if (obsolete || controller.signal.aborted) return;
        options.validate?.(response);
        data.value = response.data;
        meta.value = response.meta;
        lastCompletedKey = reqKey;
        lastAttempt = attempt;
      } catch (cause) {
        if (obsolete || controller.signal.aborted || isAbortError(cause)) return;
        lastCompletedKey = null;
        if (!keepPrevious) {
          data.value = null;
          meta.value = undefined;
        }
        error.value = cause instanceof Error ? cause.message : '数据暂不可用';
      } finally {
        if (!obsolete) {
          pending.value = false;
        }
      }
    },
    { immediate: options.immediate ?? true },
  );

  return {
    data,
    meta,
    pending,
    error,
    retry: () => {
      lastCompletedKey = null;
      attempts.value++;
    },
  };
}
