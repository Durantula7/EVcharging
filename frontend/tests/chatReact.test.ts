// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { streamChatTurn } from '../src/api/chat';
import { buildEChartsOption } from '../src/pages/chat/charting/echartsOption';
import { projectOutput, useChatThreadStore } from '../src/stores/chatThread';
import { useDashboardStore } from '../src/stores/dashboard';

const events = readFileSync('../docs/p2-react/hybrid-turn.ndjson', 'utf8')
  .trim()
  .split(/\r?\n/)
  .map((line) => JSON.parse(line));
const first = events[0];
const last = events.at(-1);
const req = { session_id: first.session_id, message: '比较两天充电量' };
const encode = (items: unknown[]) =>
  new TextEncoder().encode(items.map((e) => JSON.stringify(e) + '\n').join(''));
const streamHeaders = { 'Content-Type': 'application/x-ndjson' };

function openStream() {
  let writer!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      writer = c;
    },
  });
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(body, { headers: streamHeaders })),
  );
  const store = useChatThreadStore();
  store.session = req.session_id;
  return { store, done: store.ask(req.message), writer };
}

beforeEach(() => {
  setActivePinia(createPinia());
  useDashboardStore().mockEnabled = false;
});
afterEach(() => {
  vi.unstubAllGlobals();
  localStorage.clear();
});

describe('P2 observations and request boundaries', () => {
  it('keeps both decisions and batches, and projects only the selected evidence', async () => {
    const { store, writer, done } = openStream();
    writer.enqueue(
      encode([
        ...events.slice(0, 8),
        { type: 'answer_delta', delta: '未核验下降 99%' },
        { type: 'partial', output: { ...events[7].output, verified: false, answer: '错误分项' } },
      ]),
    );
    await vi.waitFor(() => expect(store.pending?.outputs).toHaveLength(1));
    expect(store.pending?.outputs[0].answer).toContain('30 降至 20');
    writer.enqueue(encode(events.slice(8, -1)));
    await vi.waitFor(() => expect(store.pending?.outputs).toHaveLength(2));
    expect(store.pending?.steps.map((s) => s.step_id)).toEqual(
      last.data.steps.map((s: { step_id: string }) => s.step_id),
    );
    expect(store.pending?.plan.map((p) => p.batch_id)).toEqual(['b1', 'b1', 'b2', 'b2']);
    expect(store.pending?.trace).toHaveLength(3);
    store.selectOutput('stream', 'aligned_comparison');
    writer.enqueue(encode([last]));
    writer.close();
    await done;
    store.syncModeStorage();
    expect(store.activeTurn?.result.steps?.map((s) => s.step_id)).toContain('d3');
    expect(store.activeTurn?.result.answer).toContain('方向相反');
    expect(projectOutput(store.activeTurn!).result.answer).toContain('15 增至 20');
    expect(projectOutput(store.activeTurn!).result.trace.map((t) => t.task_id)).toEqual(['q1', 'q3']);
  });

  it.each(['stop', 'disconnect'])(
    'retains verified outputs after %s without presenting a draft',
    async (how) => {
      const { store, writer, done } = openStream();
      writer.enqueue(encode([...events.slice(0, 8), { type: 'answer_replace', answer: '未核验' }]));
      await vi.waitFor(() => expect(store.pending?.outputs).toHaveLength(1));
      if (how === 'stop') store.abortPending();
      else writer.close();
      expect(await done).toBeNull();
      expect(store.activeTurn?.result.status).toBe('partial');
      expect(store.activeTurn?.result.answer).toContain('30 降至 20');
      expect(store.activeTurn?.result.answer).not.toContain('未核验');
      expect(store.activeTurn?.result.outputs).toHaveLength(1);
    },
  );

  it.each([
    [{ ...first, session_id: 'other' }, last],
    [first, { ...last, meta: { ...last.meta, request_id: 'other' } }],
    [first, { ...last, data: { ...last.data, turn_id: 'other' } }],
    [first, { ...last, data: { ...last.data, session_id: 'other' } }],
    [first, { ...events[7], request_id: 'other' }, last],
    [last],
  ])('rejects a foreign or missing stream identity %#', async (...items) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(encode(items), { headers: streamHeaders })),
    );
    const seen = vi.fn();
    await expect(streamChatTurn(req, { onEvent: seen })).rejects.toThrow(/标识/);
    expect(seen.mock.calls.some(([event]) => ['partial', 'final'].includes(event.type))).toBe(false);
  });

  it('rejects JSON from another session or another paused turn', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json(last)),
    );
    await expect(streamChatTurn({ ...req, session_id: 'other' })).rejects.toThrow(/标识/);
    await expect(streamChatTurn({ ...req, resume: { turn_id: 'other' } })).rejects.toThrow(/标识/);
  });

  it('checks the server request header for both content types', async () => {
    const headers = { 'X-Request-Id': 'different' };
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(Response.json(last, { headers }))
        .mockResolvedValueOnce(
          new Response(encode([first, last]), { headers: { ...headers, ...streamHeaders } }),
        ),
    );
    await expect(streamChatTurn(req)).rejects.toThrow(/标识/);
    await expect(streamChatTurn(req)).rejects.toThrow(/标识/);
  });

  it('retains a resume draft when SQLite could not save the confirmed turn', async () => {
    const store = useChatThreadStore();
    store.session = req.session_id;
    store.pause = {
      turnId: first.turn_id,
      clarify: { question: '哪个区？', slot: 'district', options: [], reason: '' },
    };
    const data = { ...last.data, answer: '本轮未能保存', snapshot: { saved: false } };
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ data })),
    );
    expect(await store.resume({ text: '杨浦区' })).toBeNull();
    expect(store.error).toContain('未能保存');
    expect(store.pause?.turnId).toBe(first.turn_id);
  });

  it('preserves a chart selection made while a slow history refresh is in flight', async () => {
    const store = useChatThreadStore();
    store.session = req.session_id;
    const record = {
      turn_id: first.turn_id,
      session_id: first.session_id,
      turn_index: 1,
      question: req.message,
      status: 'answered',
      result: last.data,
      view: { selectedOutputId: 'out_daily' },
      favorite: false,
      date: '2026-09-07',
      created_at: '',
      updated_at: '',
    };
    const session = {
      session_id: req.session_id,
      title: '历史',
      created_at: '',
      updated_at: '',
      turns: [record],
    };
    store.applyPersistedSession(session, { activate: true });
    let release!: () => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (path, init) => {
        if (init.method === 'PATCH') return Response.json({ data: { turn: record } });
        if (path.includes('?limit=')) return Response.json({ data: { sessions: [session] } });
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        return Response.json({ data: { session } });
      }),
    );
    const hydration = store.hydrateFromBackend();
    await vi.waitFor(() => expect(release).toBeTypeOf('function'));
    store.selectOutput(first.turn_id, 'aligned_comparison');
    store.toggleFavorite(first.turn_id);
    release();
    await hydration;
    expect(store.activeTurn?.favorite).toBe(true);
    expect(projectOutput(store.activeTurn!).result.answer).toContain('15 增至 20');
  });

  it('labels every ranked bar with the same two-decimal precision as the data table', () => {
    const option = buildEChartsOption({
      table: {
        columns: [
          { key: 'district', role: 'dimension', label: '区' },
          { key: 'value', role: 'measure', label: '充电量', unit: 'kWh' },
        ],
        rows: [
          { district: '杨浦区', value: 65432.388 },
          { district: '静安区', value: 0 },
        ],
        row_count: 2,
      },
      spec: { mark: 'bar_horizontal', encoding: { x: 'district', y: 'value' } },
    });
    const [series] = option.series as {
      label: { show: boolean; formatter: (v: { value: number }) => string };
    }[];
    expect(series.label.show).toBe(true);
    expect(series.label.formatter({ value: 65432.388 })).toBe('65,432.39');
    expect(series.label.formatter({ value: 0 })).toBe('0');
  });

  it('keeps the pause until resume/cancel is acknowledged and rejects stale server pauses', async () => {
    const store = useChatThreadStore();
    store.session = req.session_id;
    const result = {
      ...last.data,
      status: 'clarify',
      outputs: [],
      clarify: { question: '哪个区？', slot: 'district', options: [] },
    };
    const record = {
      turn_id: result.turn_id,
      session_id: store.session,
      turn_index: 1,
      question: '有多少根桩？',
      result,
      status: 'clarify',
      date: '2026-09-07',
      favorite: false,
      created_at: '',
      updated_at: '',
    };
    const session = {
      session_id: store.session,
      title: '历史',
      created_at: '',
      updated_at: '',
      pause_turn_id: null,
      turns: [record],
    };
    store.applyPersistedSession(session, { activate: true });
    expect(store.pause).toBeNull();
    store.applyPersistedSession({ ...session, pause_turn_id: result.turn_id }, { activate: true });
    expect(store.pause?.turnId).toBe(result.turn_id);
    const busy = () =>
      Response.json({ error: { code: 'SESSION_BUSY', message: '本会话忙' } }, { status: 409 });
    const fetcher = vi
      .fn()
      .mockImplementationOnce(busy)
      .mockImplementationOnce(busy)
      .mockResolvedValueOnce(
        Response.json({
          data: {
            turn: { ...record, status: 'boundary', result: { ...result, status: 'boundary', clarify: null } },
          },
        }),
      );
    vi.stubGlobal('fetch', fetcher);
    await store.resume({ text: '浦东' });
    expect(store.error).toContain('本会话忙');
    expect(store.pause?.turnId).toBe(result.turn_id);
    await store.cancelPause();
    expect(store.pause?.turnId).toBe(result.turn_id);
    await store.cancelPause();
    expect(JSON.parse(fetcher.mock.calls[2][1].body)).toEqual({
      cancel_pause: true,
      session_id: store.session,
    });
    expect(store.pause).toBeNull();
  });
});
