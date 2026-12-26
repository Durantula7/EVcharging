import type {
  GridComponentOption,
  LegendComponentOption,
  TooltipComponentOption,
} from 'echarts/components';

export const WARM_THEME_COLORS = {
  primary: '#087c78',
  primaryDark: '#155d5c',
  primarySoft: '#31aa94',
  primaryMuted: '#79b8ac',
  fault: '#ce6744',
  faultText: '#a7492f',
  faultArea: 'rgba(206, 103, 68, 0.16)',
  ink: '#192f32',
  inkDim: '#617575',
  axisLabel: '#647774',
  axisLine: '#c7d6d3',
  gridline: '#dfe7e4',
  surface: '#fffefa',
  pageBg: '#faf9f5',
  tooltipBg: '#193534',
  tooltipText: '#ffffff',
  slateBlue: '#637baa',
  amberGold: '#ba6429',
} as const;

export const CHART_PALETTE = [
  WARM_THEME_COLORS.primary,
  WARM_THEME_COLORS.slateBlue,
  WARM_THEME_COLORS.amberGold,
  WARM_THEME_COLORS.fault,
  WARM_THEME_COLORS.primarySoft,
  '#4a8b71',
  '#8b6f5c',
  '#5c8791',
] as const;

export const FAULT_WINDOW_RANGE = {
  date: '2026-09-07',
  fromSlot: 69,
  toSlot: 80,
  label: '故障窗口 17:00-20:00',
} as const;

export const WARM_GRID_OPTION: GridComponentOption = {
  left: 12,
  right: 24,
  top: 28,
  bottom: 12,
  containLabel: true,
};

export const WARM_TOOLTIP_OPTION: TooltipComponentOption = {
  renderMode: 'richText',
  backgroundColor: WARM_THEME_COLORS.tooltipBg,
  borderColor: WARM_THEME_COLORS.tooltipBg,
  borderWidth: 0,
  textStyle: {
    color: WARM_THEME_COLORS.tooltipText,
    fontSize: 12,
  },
};

export const WARM_LEGEND_OPTION: LegendComponentOption = {
  top: 0,
  right: 8,
  itemWidth: 12,
  itemHeight: 8,
  textStyle: {
    color: WARM_THEME_COLORS.inkDim,
    fontSize: 12,
  },
};

export const WARM_ECHARTS_THEME = {
  color: [...CHART_PALETTE],
  backgroundColor: WARM_THEME_COLORS.surface,
  textStyle: {
    color: WARM_THEME_COLORS.ink,
    fontFamily: "'Microsoft YaHei', 'PingFang SC', system-ui, sans-serif",
  },
  grid: WARM_GRID_OPTION,
  tooltip: WARM_TOOLTIP_OPTION,
  legend: WARM_LEGEND_OPTION,
} as const;
