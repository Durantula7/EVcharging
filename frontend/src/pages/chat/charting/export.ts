import type { ECharts } from 'echarts/core';
import type { ResultTable } from '@/api/models';
import { WARM_THEME_COLORS } from './theme';

function triggerDownload(href: string, filename: string): void {
  if (typeof document === 'undefined') return;
  const link = document.createElement('a');
  link.href = href;
  link.download = filename;
  link.style.display = 'none';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
}

export function exportChartPng(instance: ECharts | null | undefined, filename = 'chart.png'): string | null {
  if (!instance) return null;
  const dataUrl = instance.getDataURL({
    type: 'png',
    pixelRatio: 2,
    backgroundColor: WARM_THEME_COLORS.surface,
  });
  const safeName = filename.endsWith('.png') ? filename : `${filename}.png`;
  triggerDownload(dataUrl, safeName);
  return dataUrl;
}

function escapeCsvCell(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (typeof value === 'number') {
    return Number.isFinite(value) ? String(value) : '';
  }
  const str = String(value);
  if (/[",\r\n]/.test(str)) {
    return `"${str.replace(/"/g, '""')}"`;
  }
  return str;
}

export function buildCsvContent(table: ResultTable): string {
  const columns = table.columns ?? [];
  const rows = table.rows ?? [];

  const header = columns
    .map((col) => escapeCsvCell(col.unit ? `${col.label} (${col.unit})` : col.label))
    .join(',');

  const body = rows.map((row) => columns.map((col) => escapeCsvCell(row[col.key])).join(','));

  return '\uFEFF' + [header, ...body].join('\n');
}

export function exportTableCsv(table: ResultTable, filename = 'data.csv'): string {
  const csv = buildCsvContent(table);
  const safeName = filename.endsWith('.csv') ? filename : `${filename}.csv`;

  if (typeof Blob !== 'undefined' && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function') {
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' });
    const objectUrl = URL.createObjectURL(blob);
    try {
      triggerDownload(objectUrl, safeName);
    } finally {
      URL.revokeObjectURL(objectUrl);
    }
  }

  return csv;
}
