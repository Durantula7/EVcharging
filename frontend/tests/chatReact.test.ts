// @vitest-environment jsdom
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { streamChatTurn } from '../src/api/chat';
import { buildEChartsOption } from '../src/pages/chat/charting/echartsOption';
import { projectOutput, useChatThreadStore } from '../src/stores/chatThread';
import { useDashboardStore } from '../src/stores/dashboard';

const ids = {session_id: 'session-1', turn_id: 'turn-1', request_id: 'request-1'};
const first = {...ids, type: 'start', contract_version: 2};
const progress = [
  {call_id: 'main-1', title: '确认目标', actor: 'main', status: 'ok'},
  {call_id: 'data-1', title: '读取时段', actor: 'data', status: 'ok'},
  {call_id: 'tool-1', title: '核对共同网格', actor: 'tool', status: 'ok'},
];
const outputs = [
  {result_id: 'out_daily', status: 'ok', answer: '30 降至 20', trace: [{task_id:'read1'}]},
  {result_id: 'aligned_comparison', status: 'ok', answer: '15 增至 20', trace: [{task_id:'read1'}, {task_id:'read2'}]},
];
const last = {...ids, type: 'final', meta: {request_id: ids.request_id}, data: {
  contract_version: 2, session_id: ids.session_id, turn_id: ids.turn_id, status: 'answered',
  answer: '两组趋势方向相反', outputs, progress, primary_result_id: 'out_daily',
  usage: {calls:2, stages:['main','data'], tokens:0, tokens_reported:false, tool_calls:1, reads:2},
  follow_up_questions: [], unmet: [],
}};
const item = {...ids, type: 'result', output: outputs[0]};
const events = [first, ...progress.flatMap(p => [
  {...ids, type: 'progress', progress: {...p, status:'running'}},
  {...ids, type: 'progress', progress: p},
]), item, {...item, output:outputs[1]}, last];
const req = { contract_version: 2 as const, session_id: first.session_id, message: '比较两天充电量' };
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
  it('deduplicates call and result IDs, and projects only the selected evidence', async () => {
    const { store, writer, done } = openStream();
    writer.enqueue(
      encode([
        ...events.slice(0, 8),
        item,
        {...item, output: { ...outputs[0], status: 'unverified', answer:'未核验下降 99%' }},
        {...ids, type:'progress', progress:{...progress[1], status:'running'}},
      ]),
    );
    await vi.waitFor(() => expect(store.pending?.outputs).toHaveLength(1));
    expect(store.pending?.outputs[0].answer).toContain('30 降至 20');
    writer.enqueue(encode(events.slice(8, -1)));
    await vi.waitFor(() => expect(store.pending?.outputs).toHaveLength(2));
    expect(store.pending?.progress).toEqual(progress);
    store.selectOutput('stream', 'aligned_comparison');
    writer.enqueue(encode([last]));
    writer.close();
    await done;
    store.syncModeStorage();
    expect(store.activeTurn?.result.progress.map((s) => s.call_id)).toContain('tool-1');
    expect(store.activeTurn?.result.answer).toContain('方向相反');
    expect(projectOutput(store.activeTurn!).result.answer).toContain('15 增至 20');
    expect(projectOutput(store.activeTurn!).result.trace.map((t) => t.task_id)).toEqual(['read1', 'read2']);
  });

  it('replaces streamed cards with the final list and keeps failed attempts in progress only', async () => {
    const { store, writer, done } = openStream();
    const stale = { ...item, output: { ...outputs[0], status:'insufficient', answer:'已失效' } };
    writer.enqueue(encode([first, stale, {...item, output: outputs[1]}, item]));
    await vi.waitFor(() => expect(store.pending?.outputs).toHaveLength(2));
    store.selectOutput('stream', outputs[1].result_id);
    const data = {
      ...last.data, outputs:[outputs[0]], progress:[{...progress[1], status:'failed'}, progress[2]],
    };
    writer.enqueue(encode([{...last, data}]));
    writer.close();
    await done;
    store.syncModeStorage();
    expect(store.activeTurn?.result).toEqual(data);
    expect(store.activeTurn?.view?.selectedOutputId).toBe(outputs[0].result_id);
    store.referenceResult(ids.turn_id, outputs[1].result_id);
    expect(store.focus).toBeNull();
  });

  it.each(['button', 'draft'])('rechecks a disconnected turn after a busy lease via %s', async via => {
    const { store, writer, done } = openStream();
    writer.enqueue(encode([first, item]));
    writer.close();
    expect(await done).toBeNull();
    const session = {
      session_id: ids.session_id, title: '前一轮', created_at: '', updated_at: '',
      turns: [{...ids, turn_index:1, question:req.message, status:last.data.status, result:last.data}],
    };
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(null, {status:404}))
      .mockResolvedValueOnce(Response.json({error:{code:'SESSION_BUSY',message:'会话正在写入'}}, {status:409}))
      .mockResolvedValueOnce(Response.json({data:{session}}));
    vi.stubGlobal('fetch', fetcher);
    expect(await store.retryFailed()).toBeNull();
    expect(store.error).toContain('SESSION_BUSY');
    const answer = via === 'draft' ? await store.ask(req.message) : await store.retryFailed();
    expect(answer).toEqual(last.data);
    expect(fetcher.mock.calls.map(([,init]) => init.method)).toEqual(['GET', 'POST', 'GET']);
    expect(store.activeTurn?.interrupted).toBeFalsy();
    expect(store.sessionTurns).toHaveLength(1);
  });

  it('keeps the payload and client ID across header loss and draft retries, then rotates on success', async () => {
    const store = useChatThreadStore();
    store.session = req.session_id;
    const fetcher = vi.fn()
      .mockRejectedValueOnce(new Error('断开'))
      .mockResolvedValueOnce(Response.json({error:{code:'SESSION_BUSY',message:'前一轮仍在执行'}}, {status:409}))
      .mockResolvedValueOnce(new Response(encode([first, last]), {headers:streamHeaders}))
      .mockResolvedValueOnce(Response.json({...last, data:{...last.data, turn_id:'turn-2'}}));
    vi.stubGlobal('fetch', fetcher);
    await store.ask(req.message);
    useDashboardStore().focusDistrict = '浦东新区';
    await store.retryFailed();
    expect(await store.ask(req.message)).toEqual(last.data);
    await store.ask(req.message);
    const sent = fetcher.mock.calls.map(([,init]) => JSON.parse(init.body));
    expect(sent[0].client_turn_id).toMatch(/^[a-zA-Z0-9_-]{8,80}$/);
    expect(sent[1]).toEqual(sent[0]);
    expect(sent[2]).toEqual(sent[0]);
    expect(sent[3].client_turn_id).not.toBe(sent[0].client_turn_id);
    expect(store.sessionTurns).toHaveLength(2);
  });

  it('does not offer a conflicting idempotency key for retry', async () => {
    const store = useChatThreadStore();
    store.session = req.session_id;
    const conflict = {code:'IDEMPOTENCY_CONFLICT', message:'请求标识冲突'};
    const fetcher = vi.fn()
      .mockResolvedValueOnce(Response.json({error:conflict}, {status:409}))
      .mockResolvedValueOnce(Response.json(last));
    vi.stubGlobal('fetch', fetcher);
    await store.ask(req.message);
    expect(store.error).toContain(conflict.message);
    expect(await store.retryFailed()).toBeNull();
    expect(fetcher).toHaveBeenCalledTimes(1);
    await store.ask(req.message);
    const sent = fetcher.mock.calls.map(([,init]) => JSON.parse(init.body));
    expect(sent[1].client_turn_id).not.toBe(sent[0].client_turn_id);
  });

  it.each(['stop', 'disconnect'])(
    'retains verified outputs after %s without presenting a draft',
    async (how) => {
      const { store, writer, done } = openStream();
      writer.enqueue(encode(events.slice(0, 8)));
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
    [first, {...ids, type:'heartbeat', turn_id:'other'}, last],
    [first, {...ids, type:'error', request_id:'other'}, last],
    [first, {...ids, type:'progress', session_id:undefined}, last],
    [{...first, contract_version:1}, last],
    [last],
  ])('rejects a foreign or missing stream identity %#', async (...items) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(encode(items), { headers: streamHeaders })),
    );
    const seen = vi.fn();
    await expect(streamChatTurn(req, { onEvent: seen })).rejects.toThrow(/标识/);
    expect(seen.mock.calls.some(([event]) => ['result', 'final'].includes(event.type))).toBe(false);
  });

  it('rejects JSON from another session or another paused turn', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json(last)),
    );
    await expect(streamChatTurn({ ...req, session_id: 'other' })).rejects.toThrow(/标识/);
    await expect(streamChatTurn({ ...req, resume: { turn_id: 'other' } })).rejects.toThrow(/标识/);
    await expect(streamChatTurn({ ...req, client_turn_id: 'new-turn', followup: {
      turn_id: ids.turn_id, choice_id: 'switch',
    } })).rejects.toThrow(/标识/);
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

  it.each(['resume', 'followup', 'cancel'])('REV-F1 clears an expired %s and ignores stale rehydration', async how => {
    const store = useChatThreadStore();
    const clarify = {question:'哪个区？', options:[{id:'yangpu',label:'杨浦区'}], reason:'请选择范围'};
    const status = how === 'followup' ? 'partial' : 'clarify';
    const detail = {
      session_id: req.session_id, title:'测试', created_at:'', updated_at:'',
      turns:[{ ...ids, turn_index:1, favorite:false, question:req.message, date:'2026-09-07',
        created_at:'', updated_at:'', status, result:{...last.data, status, clarify, outputs:how === 'followup' ? outputs : []} }],
    };
    store.applyPersistedSession(detail, {activate:true});
    expect(store.pause?.turnId).toBe(ids.turn_id);
    vi.stubGlobal('fetch', vi.fn(async (path, init) => {
      if (init.method === 'POST' || init.method === 'PATCH') {
        return Response.json({error:{code:'PAUSE_EXPIRED',message:'确认已过期'}}, {status:409});
      }
      return Response.json({data: path.includes('?limit=') ? {sessions:[detail]} : {session:detail}});
    }));
    if (how === 'resume') await store.resume({text:'杨浦区'});
    else if (how === 'followup') await store.resume({choiceId:'yangpu'});
    else await store.cancelPause();
    await vi.waitFor(() => expect(store.hydrating).toBe(false));
    expect(store.pending).toBeNull();
    expect(store.pause).toBeNull();
    store.syncModeStorage();
    store.applyPersistedSession(detail, {activate:true});
    expect(store.pause).toBeNull();
    expect(store.activeTurn?.view?.dismissed).toBe(true);
  });

  it('reconciles a committed followup on stream loss without resubmitting the choice', async () => {
    const store = useChatThreadStore();
    const result = { ...last.data, status:'partial', clarify:{
      question:'要补查吗？', options:[{id:'retry', label:'补查'}], reason:'部分结果缺失',
    } };
    const record = { ...ids, turn_index:1, favorite:false, question:req.message, date:'2026-09-07',
      created_at:'', updated_at:'', status:'partial', result };
    const detail = { session_id:req.session_id, title:'已保存', created_at:'', updated_at:'',
      turns:[record], pause_turn_id:result.turn_id };
    store.applyPersistedSession(detail, { activate:true });
    const turn_id = 'second-turn';
    const next = { ...record, turn_id, turn_index:2, status:'answered', result:{ ...last.data, turn_id } };
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(encode([{ ...first, turn_id }]), { headers:streamHeaders }))
      .mockResolvedValueOnce(Response.json({ data:{ sessions:[detail] } }))
      .mockResolvedValueOnce(Response.json({ data:{ session:{ ...detail, pause_turn_id:null, turns:[record,next] } } }));
    vi.stubGlobal('fetch', fetcher);
    await store.resume({ choiceId:'retry' });
    await vi.waitFor(() => expect(store.hydrating).toBe(false));
    expect(fetcher.mock.calls.map(([,init]) => init.method)).toEqual(['POST','GET','GET']);
    expect(store.pause).toBeNull();
    expect(store.order).toEqual([ids.turn_id,turn_id]);
    expect(store.activeId).toBe(turn_id);
    expect(store.error).toBe('');
  });

  it.each([
    ['a', 'b', false], ['b', 'a', false], ['a', 'b', true], ['b', 'a', true],
  ] as const)('REV-F3 reconciles deletes %s then %s, failure=%s', async (first, second, fail) => {
    const store = useChatThreadStore();
    const session = (id: string) => ({
      session_id:id, title:id, created_at:'', updated_at:'',
      turns:[{session_id:id, turn_id:id, turn_index:1, favorite:false, question:id, date:'2026-09-07',
        created_at:'', updated_at:'', status:'answered', result:{...last.data, session_id:id, turn_id:id}}],
    });
    for (const id of ['a','b','c']) store.applyPersistedSession(session(id), {activate:true});
    const releases = new Map<string,(response:Response)=>void>();
    const fetcher = vi.fn((path:string) => new Promise<Response>(resolve => releases.set(path.split('/').pop()!,resolve)));
    vi.stubGlobal('fetch', fetcher);
    const done = Promise.all([store.deleteSession('a'), store.deleteSession('b'), store.deleteSession('a')]);
    expect(fetcher).toHaveBeenCalledTimes(2);
    for (const id of [first, second]) {
      releases.get(id)!(Response.json({data:{deleted:true,session_id:id}}, {status:fail && id==='b' ? 500 : 200}));
      await vi.waitFor(() => expect(store.deleting.has(id)).toBe(false));
    }
    await done;
    store.applyPersistedSession(session('a'), {activate:true});
    expect(store.session).toBe('c');
    expect(store.order).toEqual(fail ? ['b','c'] : ['c']);
    store.syncModeStorage();
    expect(store.order).toEqual(fail ? ['b','c'] : ['c']);
  });

  it('retains a resume draft when SQLite could not save the confirmed turn', async () => {
    const store = useChatThreadStore();
    store.session = req.session_id;
    store.pause = {
      turnId: first.turn_id,
      clarify: { question: '哪个区？', slot: 'district', options: [], reason: '' },
    };
    const error = {message:'本轮未能保存', code:'HISTORY_UNAVAILABLE'};
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ error }, {status:503})),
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
