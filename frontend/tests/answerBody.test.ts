// @vitest-environment jsdom
import { createApp } from 'vue';
import { describe, expect, it } from 'vitest';
import AnswerBody from '../src/pages/chat/components/AnswerBody.vue';

function mount(text: string) {
  const root = document.createElement('div');
  const app = createApp(AnswerBody, { text });
  app.mount(root);
  return { root, app };
}

describe('AnswerBody markdown rendering', () => {
  it('renders a markdown table from a model answer as an HTML table with no raw pipes', () => {
    const { root, app } = mount(
      '一、全市 9 月 1 日充电负荷\n2026-09-01 全市充电负荷合计 10,267,076.30 kW。\n\n'
      + '二、闵行区各街道/镇 9 月 1 日车流量\n共 11 个街镇：\n\n'
      + '| 街镇 | 车流量（辆） |\n|---|---|\n| 华漕镇 | 242,369 |\n| 新虹街道 | 231,335 |\n| 吴泾镇 | 4,465 |\n',
    );
    try {
      const table = root.querySelector('table.answer-table')!;
      expect(table).not.toBeNull();
      expect([...table.querySelectorAll('thead th')].map(th => th.textContent?.trim())).toEqual(['街镇', '车流量（辆）']);
      expect(table.querySelectorAll('tbody tr')).toHaveLength(3);
      expect(table.querySelector('tbody tr td')?.textContent?.trim()).toBe('华漕镇');
      expect(root.textContent).toContain('一、全市 9 月 1 日充电负荷');
      expect(root.textContent).not.toContain('|---|');
      expect(root.textContent).not.toContain('| 华漕镇 |');
      expect(root.querySelectorAll('h5.answer-heading').length).toBeGreaterThanOrEqual(2);
    } finally {
      app.unmount();
    }
  });

  it('renders bullets, bold text and plain paragraphs while keeping readable line breaks', () => {
    const { root, app } = mount('**说明**：车流仅统计有效观测\n- 缺测格窗未按零计算\n- 数据为历史离线数据\n\n1. 第一项\n2. 第二项');
    try {
      expect(root.querySelector('strong')?.textContent).toBe('说明');
      expect(root.querySelectorAll('ul.answer-list li')).toHaveLength(2);
      expect(root.querySelectorAll('ol.answer-list li')).toHaveLength(2);
      expect(root.querySelector('.answer-paragraph')?.textContent).toContain('车流仅统计有效观测');
    } finally {
      app.unmount();
    }
  });

  it('keeps simple answers unchanged as plain text', () => {
    const { root, app } = mount('全市 2026-09-01 车流量合计 20,832,904 辆。\n车流仅统计有效观测。');
    try {
      expect(root.querySelectorAll('p.answer-paragraph')).toHaveLength(1);
      expect(root.querySelector('strong')).toBeNull();
      expect(root.textContent).toContain('20,832,904');
    } finally {
      app.unmount();
    }
  });
});
