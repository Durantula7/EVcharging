// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createPinia, setActivePinia, type Pinia } from 'pinia';
import { createApp, nextTick, type App } from 'vue';
import { createMemoryHistory, createRouter, type Router } from 'vue-router';
import type { ChatTurnData } from '../src/api/models';
import { useChatThreadStore } from '../src/stores/chatThread';
import { useDashboardStore } from '../src/stores/dashboard';
import ChatPage from '../src/pages/chat/ChatPage.vue';
import NavBar from '../src/components/layout/NavBar.vue';

function makeTurn(sessionId: string, turnId: string): ChatTurnData {
  return {
    contract_version: 2,
    turn_id: turnId,
    session_id: sessionId,
    status: 'answered',
    answer: '回答 ' + turnId,
    unmet: [],
    follow_up_questions: [],
    primary_result_id: undefined,
    outputs: [],
    progress: [],
    usage: null,
  };
}

function seedSession(store: ReturnType<typeof useChatThreadStore>, id: string, title: string, activate = false) {
  const turnId = `${id}-turn-1`;
  store.applyPersistedSession(
    {
      session_id: id,
      title,
      archived: false,
      created_at: '',
      updated_at: '',
      turns: [
        {
          session_id: id,
          turn_id: turnId,
          turn_index: 1,
          favorite: false,
          question: title,
          date: '2026-09-07',
          created_at: '',
          updated_at: '',
          status: 'answered',
          result: makeTurn(id, turnId),
        },
      ],
    },
    { activate },
  );
}

async function mountWithPinia(component: unknown, configure?: (pinia: Pinia) => void) {
  const router: Router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/chat', name: 'chat', component },
      { path: '/:pathMatch(.*)*', component: { template: '<div/>' } },
    ],
  });
  await router.push('/chat');
  const pinia = createPinia();
  setActivePinia(pinia);
  configure?.(pinia);
  const root = document.createElement('div');
  document.body.appendChild(root);
  const app: App = createApp(component as Parameters<typeof createApp>[0]).use(pinia).use(router);
  app.mount(root);
  await nextTick();
  return {
    root,
    store: useChatThreadStore(),
    cleanup: () => {
      app.unmount();
      root.remove();
    },
  };
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => Response.json({ meta: {}, data: { cards: [], sessions: [] } })),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  localStorage.clear();
  sessionStorage.clear();
});

describe('顶部标题与 OpenCode 风格会话 chrome', () => {
  it('keeps the full main platform title without ellipsis truncation metadata', async () => {
    const { root, cleanup } = await mountWithPinia(NavBar);
    try {
      const h1 = root.querySelector('h1')!;
      expect(h1.textContent).toBe('上海市车桩网充电服务运行监测平台');
      expect(h1.getAttribute('title')).toBe('上海市车桩网充电服务运行监测平台');
      expect(root.querySelectorAll('.banks .skyline')).toHaveLength(2);
    } finally {
      cleanup();
    }
  });

  it('Tab fills the placeholder example when empty, while Shift+Tab and non-empty Tab keep normal focus', async () => {
    const { root, store, cleanup } = await mountWithPinia(ChatPage, () => {
      useDashboardStore().mockEnabled = true;
    });
    try {
      const textarea = root.querySelector<HTMLTextAreaElement>('textarea[aria-label="输入问题"]')!;
      const tabKey = (init: KeyboardEventInit = {}) =>
        new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true, ...init });

      const firstTab = tabKey();
      textarea.dispatchEvent(firstTab);
      await nextTick();
      expect(firstTab.defaultPrevented).toBe(true);
      expect(textarea.value).toBe('浦东新区充电量前 5 街道？');
      expect(root.querySelector('.composer-hint')?.textContent).toBe('Enter 发送');

      // Non-empty input lets Tab move focus normally.
      const secondTab = tabKey();
      textarea.dispatchEvent(secondTab);
      expect(secondTab.defaultPrevented).toBe(false);

      // Clear draft, Shift+Tab must never insert text or block reverse tab navigation.
      textarea.value = '';
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
      await nextTick();
      expect(root.querySelector('.composer-hint')?.textContent).toContain('Tab 填入示例');
      const shiftTab = tabKey({ shiftKey: true });
      textarea.dispatchEvent(shiftTab);
      expect(shiftTab.defaultPrevented).toBe(false);
      expect(textarea.value).toBe('');

      // Busy/pending composer does not hijack Tab either.
      textarea.value = '';
      textarea.dispatchEvent(new Event('input', { bubbles: true }));
      store.pending = { question: '查询中', progress: [], outputs: [] };
      await nextTick();
      const busyTab = tabKey();
      textarea.dispatchEvent(busyTab);
      expect(busyTab.defaultPrevented).toBe(false);
      expect(textarea.value).toBe('');
    } finally {
      cleanup();
    }
  });

  it('opens history conversations as browser tabs, closes tabs non-destructively and switches empty draft tabs', async () => {
    const { root, store, cleanup } = await mountWithPinia(ChatPage, (pinia) => {
      useDashboardStore().mockEnabled = true;
      const store = useChatThreadStore(pinia);
      seedSession(store, 'sess-a', '全市车流量总和', true);
      seedSession(store, 'sess-b', '闵行区充电负荷');
      seedSession(store, 'sess-c', '浦东充电桩数量');
    });
    try {
      // Only the active session starts as an open tab, and history is hidden by default.
      expect(root.querySelectorAll('.session-tab')).toHaveLength(1);
      expect(root.querySelector('.session-rail')).toBeNull();
      // Toolbar left side only keeps the icon-only history toggle; no 返回大屏 / 新对话 buttons.
      const left = root.querySelector('.sub-left')!;
      expect(left.children).toHaveLength(1);
      const historyBtn = left.firstElementChild!;
      expect(historyBtn.classList.contains('history-toggle')).toBe(true);
      expect(historyBtn.querySelector('svg')).not.toBeNull();
      expect(historyBtn.textContent?.trim()).toBe('');
      expect(root.querySelector('.back-link, .new-chat-btn, .new-chat-inline')).toBeNull();
      // 收藏夹 drawer entry and drawer are removed.
      expect(root.querySelector('.fav-drawer-btn, [aria-label="收藏夹"], .favorites-drawer')).toBeNull();

      const railToggle = root.querySelector<HTMLButtonElement>('[data-testid="session-switcher"]')!;
      railToggle.click();
      await nextTick();
      expect(root.querySelector('.session-rail')).not.toBeNull();
      expect(root.querySelectorAll('.rail-item')).toHaveLength(3);

      // Clicking a history item opens a new tab and activates it (no duplicate on re-click).
      const clickRailSession = (id: string) => {
        const row = Array.from(root.querySelectorAll<HTMLElement>('.rail-item')).find(
          (el) => el.getAttribute('data-session-id') === id,
        )!;
        row.querySelector<HTMLButtonElement>('.rail-item-main')!.click();
      };
      clickRailSession('sess-b');
      await vi.waitFor(() => expect(store.session).toBe('sess-b'));
      await nextTick();
      expect(root.querySelectorAll('.session-tab')).toHaveLength(2);
      expect(
        root.querySelector('.session-tab.active')?.getAttribute('data-session-id'),
      ).toBe('sess-b');

      clickRailSession('sess-b');
      await nextTick();
      expect(root.querySelectorAll('.session-tab')).toHaveLength(2);

      // Opening another item then clicking an open tab switches back.
      clickRailSession('sess-c');
      await vi.waitFor(() => expect(store.session).toBe('sess-c'));
      await nextTick();
      const tabA = root.querySelector<HTMLButtonElement>(
        '.session-tab[data-session-id="sess-a"] .session-tab-main',
      )!;
      tabA.click();
      await vi.waitFor(() => expect(store.session).toBe('sess-a'));

      // Closing the active tab activates its neighbor without deleting the session.
      root
        .querySelector<HTMLButtonElement>('.session-tab[data-session-id="sess-a"] .session-tab-close')!
        .click();
      await vi.waitFor(() => expect(store.session).toBe('sess-b'));
      expect(root.querySelectorAll('.session-tab')).toHaveLength(2);
      expect(store.sessions.some((s) => s.id === 'sess-a')).toBe(true);

      // Deleting from history actually deletes the session and removes its open tab.
      const betaRow = Array.from(root.querySelectorAll<HTMLElement>('.rail-item')).find(
        (el) => el.getAttribute('data-session-id') === 'sess-b',
      )!;
      betaRow.querySelector<HTMLButtonElement>('.session-del')!.click();
      await vi.waitFor(() => expect(store.deleted.has('sess-b')).toBe(true));
      await nextTick();
      expect(root.querySelectorAll('.session-tab[data-session-id="sess-b"]')).toHaveLength(0);

      // Multiple empty draft tabs can be created and switched between (no 404/no-op).
      root.querySelector<HTMLButtonElement>('.new-tab-btn')!.click();
      await nextTick();
      const draft1 = store.session;
      root.querySelector<HTMLButtonElement>('.new-tab-btn')!.click();
      await nextTick();
      const draft2 = store.session;
      expect(draft2).not.toBe(draft1);
      // sess-c remains open in its own tab alongside the two draft tabs.
      expect(root.querySelectorAll('.session-tab')).toHaveLength(3);

      root
        .querySelector<HTMLButtonElement>(`.session-tab[data-session-id="${draft1}"] .session-tab-main`)!
        .click();
      await vi.waitFor(() => expect(store.session).toBe(draft1));
      expect(store.sessionTurns).toHaveLength(0);

      root
        .querySelector<HTMLButtonElement>(`.session-tab[data-session-id="${draft2}"] .session-tab-main`)!
        .click();
      await vi.waitFor(() => expect(store.session).toBe(draft2));

      // Closing every open tab leaves one fresh new-conversation tab, like a browser.
      const closeButtons = () =>
        Array.from(root.querySelectorAll<HTMLButtonElement>('.session-tab-close'));
      while (closeButtons().length > 1) {
        closeButtons()[0]!.click();
        await nextTick();
        await nextTick();
      }
      root.querySelector<HTMLButtonElement>('.session-tab-close')!.click();
      await vi.waitFor(() => expect(root.querySelectorAll('.session-tab')).toHaveLength(1));
      expect(root.querySelector('.session-tab-title')?.textContent).toBe('新对话');
    } finally {
      cleanup();
    }
  });

  it('switching to an unsaved draft tab does not fetch a backend session record', async () => {
    setActivePinia(createPinia());
    useDashboardStore().mockEnabled = false;
    const store = useChatThreadStore();
    const draftId = 'draft-unsaved-tab';
    const fetcher = vi.fn();
    vi.stubGlobal('fetch', fetcher);
    await store.switchSession(draftId, { allowEmptyDraft: true });
    expect(store.session).toBe(draftId);
    expect(store.activeId).toBe('');
    expect(fetcher).not.toHaveBeenCalled();
  });
});
