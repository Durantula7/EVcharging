<script setup lang="ts">
import { computed } from 'vue';

const props = defineProps<{ text: string }>();

type Seg = { text: string; strong?: boolean; code?: boolean };

type Block =
  | { kind: 'paragraph'; lines: Seg[][] }
  | { kind: 'heading'; segs: Seg[] }
  | { kind: 'bullets'; items: Seg[][]; ordered?: boolean }
  | { kind: 'table'; header: Seg[][]; rows: Seg[][][] };

function parseInline(raw: string): Seg[] {
  const out: Seg[] = [];
  const text = String(raw ?? '');
  const re = /\*\*([^*]+)\*\*|`([^`]+)`/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) {
    if (m.index > last) out.push({ text: text.slice(last, m.index) });
    if (m[1] != null) out.push({ text: m[1], strong: true });
    else if (m[2] != null) out.push({ text: m[2], code: true });
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push({ text: text.slice(last) });
  return out.length ? out : [{ text: '' }];
}

function splitTableRow(line: string): string[] {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map(cell => cell.trim());
}

function isTableSeparator(line: string) {
  const s = line.trim();
  if (!s.includes('-')) return false;
  const cells = splitTableRow(s);
  return cells.length > 0 && cells.every(c => /^:?-{2,}:?$/.test(c.replace(/\s+/g, '')));
}

const blocks = computed<Block[]>(() => {
  const lines = String(props.text || '').replace(/\r\n/g, '\n').split('\n');
  const out: Block[] = [];
  let i = 0;

  const pushParagraph = (buffer: string[]) => {
    if (!buffer.length) return;
    out.push({ kind: 'paragraph', lines: buffer.map(parseInline) });
    buffer.length = 0;
  };
  let para: string[] = [];

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    // Markdown table: header row followed by a |---|---| separator
    if (trimmed.startsWith('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      pushParagraph(para);
      const header = splitTableRow(trimmed).map(parseInline);
      i += 2;
      const rows: Seg[][][] = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(splitTableRow(lines[i]).map(parseInline));
        i++;
      }
      out.push({ kind: 'table', header, rows });
      continue;
    }

    if (!trimmed) {
      pushParagraph(para);
      i++;
      continue;
    }

    const heading = trimmed.match(/^#{1,6}\s+(.*)$/);
    if (heading) {
      pushParagraph(para);
      out.push({ kind: 'heading', segs: parseInline(heading[1]) });
      i++;
      continue;
    }

    // Bullet or numbered list items
    if (/^[-*•]\s+/.test(trimmed) || /^\d+[.、)]\s+/.test(trimmed)) {
      pushParagraph(para);
      const ordered = /^\d+[.、)]\s+/.test(trimmed);
      const items: Seg[][] = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        const bullet = cur.match(/^(?:[-*•]\s+)(.*)$/);
        const numbered = cur.match(/^\d+[.、)]\s+(.*)$/);
        if (ordered && numbered) items.push(parseInline(numbered[1]));
        else if (!ordered && bullet) items.push(parseInline(bullet[1]));
        else break;
        i++;
      }
      out.push({ kind: 'bullets', items, ordered });
      continue;
    }

    // Sub-heading like "一、..." or "说明：" on its own line
    if (/^[一二三四五六七八九十]+、/.test(trimmed)) {
      pushParagraph(para);
      out.push({ kind: 'heading', segs: parseInline(trimmed) });
      i++;
      continue;
    }

    para.push(trimmed);
    i++;
  }
  pushParagraph(para);
  return out;
});
</script>

<template>
  <div class="answer-rich">
    <template v-for="(block, bi) in blocks" :key="bi">
      <div v-if="block.kind === 'table'" class="answer-table-wrap">
        <table class="answer-table">
          <thead>
            <tr>
              <th v-for="(cell, ci) in block.header" :key="ci">
                <template v-for="(seg, si) in cell" :key="si">
                  <strong v-if="seg.strong">{{ seg.text }}</strong>
                  <code v-else-if="seg.code">{{ seg.text }}</code>
                  <span v-else>{{ seg.text }}</span>
                </template>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, ri) in block.rows" :key="ri">
              <td v-for="(cell, ci) in row" :key="ci">
                <template v-for="(seg, si) in cell" :key="si">
                  <strong v-if="seg.strong">{{ seg.text }}</strong>
                  <code v-else-if="seg.code">{{ seg.text }}</code>
                  <span v-else>{{ seg.text }}</span>
                </template>
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <h5 v-else-if="block.kind === 'heading'" class="answer-heading">
        <template v-for="(seg, si) in block.segs" :key="si">
          <strong v-if="seg.strong">{{ seg.text }}</strong>
          <code v-else-if="seg.code">{{ seg.text }}</code>
          <span v-else>{{ seg.text }}</span>
        </template>
      </h5>

      <component
        :is="block.ordered ? 'ol' : 'ul'"
        v-else-if="block.kind === 'bullets'"
        class="answer-list"
        :class="{ ordered: block.ordered }"
      >
        <li v-for="(item, ii) in block.items" :key="ii">
          <template v-for="(seg, si) in item" :key="si">
            <strong v-if="seg.strong">{{ seg.text }}</strong>
            <code v-else-if="seg.code">{{ seg.text }}</code>
            <span v-else>{{ seg.text }}</span>
          </template>
        </li>
      </component>

      <p v-else class="answer-paragraph">
        <template v-for="(line, li) in block.lines" :key="li">
          <br v-if="li" />
          <template v-for="(seg, si) in line" :key="si">
            <strong v-if="seg.strong">{{ seg.text }}</strong>
            <code v-else-if="seg.code">{{ seg.text }}</code>
            <span v-else>{{ seg.text }}</span>
          </template>
        </template>
      </p>
    </template>
  </div>
</template>

<style scoped>
.answer-rich {
  display: grid;
  gap: 8px;
  min-width: 0;
}

.answer-paragraph {
  margin: 0;
  font-size: inherit;
  line-height: inherit;
  color: inherit;
  overflow-wrap: anywhere;
}

.answer-heading {
  margin: 2px 0 0;
  font-size: 14px;
  font-weight: 700;
  line-height: 1.45;
  color: var(--ink, #192f32);
}

.answer-list {
  margin: 0;
  padding-left: 18px;
  display: grid;
  gap: 3px;
  font-size: inherit;
  line-height: inherit;
  color: inherit;
  overflow-wrap: anywhere;
}

.answer-list.ordered {
  list-style: decimal;
}

.answer-list li::marker {
  color: var(--teal, #087c78);
}

.answer-table-wrap {
  overflow-x: auto;
  border: 1px solid rgba(25, 47, 50, 0.09);
  border-radius: 10px;
  background: #ffffff;
}

.answer-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  line-height: 1.45;
  color: var(--ink-sub, #3d5250);
  font-variant-numeric: tabular-nums;
}

.answer-table th,
.answer-table td {
  padding: 7px 11px;
  text-align: left;
  border-bottom: 1px solid rgba(25, 47, 50, 0.06);
  white-space: nowrap;
}

.answer-table th {
  background: rgba(244, 249, 248, 0.95);
  color: var(--ink, #192f32);
  font-weight: 650;
  font-size: 11.5px;
}

.answer-table tr:last-child td {
  border-bottom: none;
}

.answer-table tbody tr:nth-child(even) td {
  background: rgba(249, 251, 250, 0.7);
}

.answer-table td:last-child {
  text-align: right;
  font-weight: 600;
  color: var(--ink, #192f32);
}

.answer-rich code {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, Menlo, Consolas, monospace);
  font-size: 0.92em;
  padding: 0 4px;
  border-radius: 4px;
  background: rgba(25, 47, 50, 0.06);
}
</style>
