import {
  timeLabel,
  type ChartSpec,
  type ChatTurnData,
  type KpiHighlight,
  type ResultTable,
} from '@/api/models';
import { isAdditiveUnit, isRatioUnit } from './compat';
import type { ChartViewConfig } from './transform';

export function isUncertifiedResult(res: ChatTurnData | null | undefined): boolean {
  if (!res) return false;
  if (typeof res.semantic?.certified === 'boolean') {
    return !res.semantic.certified;
  }
  if (res.intent === 'explore' || res.intent === 'open_sql') return true;
  const hasAiSqlStep = (res.steps ?? []).some((s) =>
    (s.tags ?? []).some((t) => /AI 生成 SQL|开放探索 SQL/.test(t)),
  );
  if (hasAiSqlStep) return true;
  if ((res.trace ?? []).some((t) => t.strategy === 'llm')) return true;
  return false;
}

export function extractBaselineFallbackNote(res: ChatTurnData | null | undefined): string {
  if (!res) return '';
  for (const row of res.table?.rows ?? []) {
    if (typeof row.source_note === 'string' && row.source_note.trim()) {
      return row.source_note.trim();
    }
  }
  const hasBaselineStep = (res.steps ?? []).some((s) =>
    (s.tags ?? []).some((t) => t.includes('均值基线')),
  );
  const hasBaselineSource = (res.sources ?? []).some(
    (s) => /均值基线|grid_slot_mean/.test(s.name || ''),
  );
  const hasBaselineTrace = (res.trace ?? []).some((t) =>
    /均值基线|grid_slot_mean/.test(`${t.source || ''} ${t.summary || ''}`),
  );
  if (hasBaselineStep || hasBaselineSource || hasBaselineTrace) {
    return '预测表暂缺，已自动降级为历史同段均值基线 (grid_slot_mean)';
  }
  return '';
}

export function formatKpiMetric(val: number, unit?: string): string {
  if (!Number.isFinite(val)) return '—';
  const trimmed = (unit || '').trim();
  if (isRatioUnit(trimmed)) {
    const pct = trimmed.toLowerCase() === 'ratio' ? val * 100 : val;
    return `${pct.toFixed(2)}%`;
  }
  const formatted = val.toLocaleString('zh-CN', { maximumFractionDigits: 2 });
  return trimmed ? `${formatted} ${trimmed}` : formatted;
}

export function formatKpiSub(sub?: string): string {
  if (!sub) return '';
  const trimmed = sub.trim();
  if (!trimmed) return '';
  if (trimmed.startsWith('(') || trimmed.startsWith('（')) return trimmed;
  return `(${trimmed})`;
}

export function computeKpiHighlights(input: {
  result: ChatTurnData | null;
  table: ResultTable;
  spec: ChartSpec;
  view?: ChartViewConfig;
}): KpiHighlight[] {
  const { result: res, table, spec, view } = input;
  if (!res) return [];
  const item = res.outputs?.find(o => o.output_id === res.primary_output_id);
  const facts = item?.facts;
  if (item && item.status !== 'ok') return [];
  if (item && facts && typeof facts.days === 'number' && typeof facts.current_kw === 'number' &&
      typeof facts.baseline_kw === 'number') {
    const kw = (n: number) => n.toLocaleString('zh-CN', {maximumFractionDigits: 2}) + ' kW';
    const pct = facts.change_pct;
    return [
      {label: facts.common_count ? `共同网格 · ${facts.common_count} 个` : '目标时段负荷', value: kw(facts.current_kw)},
      {label: `前 ${facts.days} 天同期均值`, value: kw(facts.baseline_kw)},
      {label: '相对变化', value: typeof pct === 'number' ? `${pct > 0 ? '+' : ''}${pct.toFixed(2)}%` : facts.baseline_kw === 0 ? '基线为零' : '无法计算'},
    ];
  }
  if (item && facts && typeof facts.grid_count === 'number' && typeof facts.overload_count === 'number' &&
      typeof facts.threshold === 'number') {
    return [
      {label: '预测覆盖', value: `${facts.grid_count} 个网格`},
      {label: '过载阈值', value: `> ${Number((facts.threshold * 100).toFixed(2))}%`},
      {label: item.window?.horizon === 1 ? '过载网格' : '过载网格时段', value: String(facts.overload_count)},
    ];
  }

  // Priority 1: Backend-computed highlights
  if (Array.isArray(res.highlights) && res.highlights.length > 0) {
    const cleaned = res.highlights
      .filter(
        (item) =>
          item &&
          typeof item.label === 'string' &&
          typeof item.value === 'string' &&
          item.label.trim() &&
          item.value.trim(),
      )
      .slice(0, 3)
      .map((item) => ({
        label: item.label.trim(),
        value: item.value.trim(),
        sub: item.sub?.trim() || '',
      }));
    if (cleaned.length > 0) return cleaned;
  }

  // Priority 2: Smart frontend fallback from table + spec
  if (res.chart_type === 'none' || table.rows.length === 0) return [];

  const cols = table.columns;
  const measureCols = cols.filter((c) => c.role === 'measure');
  if (measureCols.length === 0) return [];

  const targetYKey = view?.encoding?.y ?? spec.encoding?.y;
  const yCol =
    measureCols.find((c) => c.key === targetYKey) ??
    measureCols.find((c) => /actual|real/i.test(c.key) || /实际|当日/.test(c.label)) ??
    measureCols[0];
  const targetXKey = view?.encoding?.x ?? spec.encoding?.x;
  const xCol =
    cols.find((c) => c.key === targetXKey) ??
    cols.find((c) => c.role === 'time') ??
    cols.find((c) => c.role === 'dimension');

  const yUnit = yCol.unit || spec.unit || '';

  // For multi-series long/tidy tables (e.g. actual vs baseline grouped by color/dimension),
  // isolate the primary/actual series so the 3-KPI strip stays consistent with the main curve & prose.
  const explicitColorKey = view?.encoding?.color ?? spec.encoding?.color ?? null;
  let seriesCol = explicitColorKey
    ? cols.find((c) => c.key === explicitColorKey && c.key !== xCol?.key && c.key !== yCol.key)
    : undefined;

  if (!seriesCol && xCol) {
    const seenX = new Set<string>();
    let hasDuplicateX = false;
    for (const row of table.rows) {
      const k = String(row[xCol.key] ?? '');
      if (seenX.has(k)) {
        hasDuplicateX = true;
        break;
      }
      seenX.add(k);
    }
    if (hasDuplicateX) {
      seriesCol = cols.find(
        (c) => c.role === 'dimension' && c.key !== xCol.key && c.key !== yCol.key,
      );
    }
  }

  let workingRows = table.rows;
  if (seriesCol) {
    const seriesNames: string[] = [];
    for (const row of workingRows) {
      const rawName = row[seriesCol.key];
      const name = rawName == null ? '' : String(rawName).trim();
      if (name && !seriesNames.includes(name)) {
        seriesNames.push(name);
      }
    }
    if (seriesNames.length > 1) {
      const preferred =
        seriesNames.find((name) => /实际|actual|real|当日/i.test(name)) ?? seriesNames[0];
      workingRows = workingRows.filter(
        (row) => String(row[seriesCol!.key] ?? '').trim() === preferred,
      );
    }
  }

  const validPoints: Array<{ row: Record<string, unknown>; val: number }> = [];
  for (const row of workingRows) {
    const raw = row[yCol.key];
    if (typeof raw === 'number' && Number.isFinite(raw)) {
      validPoints.push({ row, val: raw });
    }
  }
  if (validPoints.length === 0) return [];

  // Single-row multi-measure fallback (skip 1-row 1-measure to avoid duplicating KpiCard)
  if (validPoints.length === 1) {
    if (measureCols.length >= 2) {
      const row = validPoints[0].row;
      return measureCols
        .filter((c) => typeof row[c.key] === 'number' && Number.isFinite(row[c.key] as number))
        .slice(0, 3)
        .map((c) => ({
          label: c.label,
          value: formatKpiMetric(row[c.key] as number, c.unit || ''),
          sub: '',
        }));
    }
    return [];
  }

  const isTimeSeries =
    spec.mark !== 'bar_horizontal' &&
    (xCol?.role === 'time' || xCol?.key === 'slot' || xCol?.key === 'time_label');

  const distinctDates = new Set(
    workingRows
      .map((row) => (typeof row.date === 'string' ? row.date.trim() : ''))
      .filter(Boolean),
  );
  const multipleDates = distinctDates.size > 1;

  function pointLabel(row: Record<string, unknown>, includeDate = true): string {
    if (!xCol) return '';
    if (xCol.key === 'slot' && typeof row.slot === 'number' && Number.isFinite(row.slot)) {
      const time = timeLabel(row.slot);
      const date = includeDate && typeof row.date === 'string' ? row.date.trim() : '';
      return date ? `${date} ${time}` : time;
    }
    return row[xCol.key] != null ? String(row[xCol.key]) : '';
  }

  if (isTimeSeries) {
    let peakPoint = validPoints[0];
    let sum = 0;
    for (const pt of validPoints) {
      sum += pt.val;
      if (pt.val > peakPoint.val) peakPoint = pt;
    }
    const avg = sum / validPoints.length;
    const peakToAvg = avg > 0 ? peakPoint.val / avg : null;

    const distinctSlots = new Set(
      validPoints
        .map(pt => Number(pt.row.slot))
        .filter(n => Number.isFinite(n)),
    );
    const completeDay =
      facts?.complete_day === true ||
      (xCol?.key === 'slot' && validPoints.length === 96 && distinctSlots.size === 96);
    const isPeriodSeries = xCol?.key === 'date';
    const partialSlots = xCol?.key === 'slot' && !completeDay;

    let peakSub = '';
    let peakSlot: number | null = null;
    if (
      xCol?.key === 'slot' &&
      typeof peakPoint.row.slot === 'number' &&
      Number.isFinite(peakPoint.row.slot)
    ) {
      peakSlot = peakPoint.row.slot;
      peakSub = pointLabel(peakPoint.row, multipleDates);
    } else if (typeof peakPoint.row.time_label === 'string' && peakPoint.row.time_label) {
      peakSub = peakPoint.row.time_label;
    } else if (xCol && peakPoint.row[xCol.key] != null) {
      peakSub = String(peakPoint.row[xCol.key]);
    }

    let ratioSub = completeDay ? '日内较平稳' : '';
    if (peakToAvg !== null && (completeDay || isPeriodSeries)) {
      if (peakSlot !== null && peakSlot >= 69 && peakSlot <= 80 && peakToAvg >= 1.8) {
        ratioSub = '晚高峰集中';
      } else if (peakToAvg >= 2.5) {
        ratioSub = '峰谷分化显著';
      } else if (peakToAvg >= 1.5) {
        ratioSub = '波峰较明显';
      }
    }

    const peakLabel = isPeriodSeries
      ? '期间峰值'
      : partialSlots ? '当前结果峰值' : '全天峰值';
    const avgLabel = isPeriodSeries
      ? '期间均值'
      : partialSlots ? '当前结果均值' : '全天均值';

    return [
      {
        label: peakLabel,
        value: formatKpiMetric(peakPoint.val, yUnit),
        sub: peakSub,
      },
      {
        label: avgLabel,
        value: formatKpiMetric(avg, yUnit),
        sub: completeDay ? '96 时段' : partialSlots ? `仅 ${validPoints.length} 个时段` : '',
      },
      peakToAvg !== null
        ? {
            label: partialSlots ? '当前峰均比' : '峰均比',
            value: `${peakToAvg.toFixed(1)}×`,
            sub: isPeriodSeries ? '' : ratioSub,
          }
        : {
            label: '覆盖时段',
            value: `${validPoints.length} 个`,
            sub: '',
          },
    ];
  }

  // Categorical / Ranking fallback
  const sorted = [...validPoints].sort((a, b) => b.val - a.val);
  const top1 = sorted[0];
  const top2 = sorted[1];
  const sum = sorted.reduce((acc, item) => acc + item.val, 0);
  const avg = sum / sorted.length;

  const top1Name = pointLabel(top1.row) || '榜首';
  const top2Name = top2 ? pointLabel(top2.row) || '次席' : '次席';
  const additive = isAdditiveUnit(yUnit, yCol.key);

  const secondKpi: KpiHighlight =
    additive && sorted.length >= 3 && sum > 0
      ? {
          label: '前 3 占比',
          value: `${((sorted.slice(0, 3).reduce((acc, item) => acc + item.val, 0) / sum) * 100).toFixed(1)}%`,
          sub: `共 ${sorted.length} 项`,
        }
      : {
          label: '次席对照',
          value: formatKpiMetric(top2.val, yUnit),
          sub: top2Name,
        };

  return [
    {
      label: '榜首对象',
      value: formatKpiMetric(top1.val, yUnit),
      sub: top1Name,
    },
    secondKpi,
    {
      label: '样本均值',
      value: formatKpiMetric(avg, yUnit),
      sub: `共 ${sorted.length} 项`,
    },
  ];
}
