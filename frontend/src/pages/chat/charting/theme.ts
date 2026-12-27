import type {
  GridComponentOption,
  LegendComponentOption,
  TooltipComponentOption,
} from 'echarts/components';

export const APPLE_FONT_SANS =
  '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", system-ui, sans-serif';

export const WARM_THEME_COLORS = {
  primary: '#087C78',
  primaryDark: '#066360',
  primarySoft: '#2E9E93',
  primaryMuted: '#79B8AC',
  fault: '#FF3B30',
  faultText: '#D93829',
  faultArea: 'rgba(255, 59, 48, 0.08)',
  faultPillBg: 'rgba(255, 59, 48, 0.11)',
  faultPillBorder: 'rgba(255, 59, 48, 0.18)',
  ink: '#192F32',
  inkDim: '#617575',
  axisLabel: '#617575',
  axisLine: 'rgba(25, 47, 50, 0.11)',
  gridline: 'rgba(25, 47, 50, 0.06)',
  surface: '#FFFEFA',
  pageBg: '#F3F3EE',
  tooltipBg: 'rgba(255, 254, 250, 0.96)',
  tooltipBorder: 'rgba(25, 47, 50, 0.10)',
  tooltipText: '#192F32',
  slateBlue: '#5B6B82',
  amberGold: '#B26A1E',
} as const;

export const CHART_PALETTE = [
  WARM_THEME_COLORS.primary,
  WARM_THEME_COLORS.slateBlue,
  WARM_THEME_COLORS.amberGold,
  WARM_THEME_COLORS.fault,
  WARM_THEME_COLORS.primarySoft,
  '#3B8A72',
  '#8C6B5D',
  '#5A8796',
] as const;

export const FAULT_WINDOW_RANGE = {
  date: '2026-09-07',
  fromSlot: 69,
  toSlot: 80,
  label: '故障窗口 17:00–20:00',
} as const;

export const WARM_GRID_OPTION: GridComponentOption = {
  left: 12,
  right: 26,
  top: 28,
  bottom: 10,
  containLabel: true,
};

export const WARM_TOOLTIP_OPTION: TooltipComponentOption = {
  backgroundColor: WARM_THEME_COLORS.tooltipBg,
  borderColor: WARM_THEME_COLORS.tooltipBorder,
  borderWidth: 1,
  padding: [10, 12],
  extraCssText:
    'border-radius: 12px; box-shadow: 0 10px 28px rgba(25, 47, 50, 0.12), 0 1px 3px rgba(25, 47, 50, 0.06); backdrop-filter: blur(18px) saturate(180%); -webkit-backdrop-filter: blur(18px) saturate(180%); font-variant-numeric: tabular-nums;',
  textStyle: {
    color: WARM_THEME_COLORS.tooltipText,
    fontSize: 12,
    fontFamily: APPLE_FONT_SANS,
  },
};

export const WARM_LEGEND_OPTION: LegendComponentOption = {
  top: 0,
  right: 8,
  itemWidth: 12,
  itemHeight: 8,
  icon: 'roundRect',
  textStyle: {
    color: WARM_THEME_COLORS.inkDim,
    fontSize: 12,
    fontFamily: APPLE_FONT_SANS,
  },
};

export const WARM_ECHARTS_THEME = {
  color: [...CHART_PALETTE],
  backgroundColor: WARM_THEME_COLORS.surface,
  textStyle: {
    color: WARM_THEME_COLORS.ink,
    fontFamily: APPLE_FONT_SANS,
  },
  grid: WARM_GRID_OPTION,
  tooltip: WARM_TOOLTIP_OPTION,
  legend: WARM_LEGEND_OPTION,
} as const;
