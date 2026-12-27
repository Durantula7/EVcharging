export const views = {
  overview: { name: '数字总览', icon: 'grid', help: '' },
  line: {
    name: '负荷趋势',
    icon: 'forecast',
    help: '点击曲线选择时间。浅色区域为验证期残差的 P05–P95 区间，故障窗口以淡红色标出。',
  },
  bars: {
    name: '逐时柱状图',
    icon: 'columns',
    help: '每小时对比相同时段的平均功率。整小时无有效实测时仅画预测柱，点击柱子定位到整点。',
  },
  scatter: {
    name: '预测散点图',
    icon: 'scatter',
    help: '每个点代表一个有效时段。虚线上方为高估，下方为低估。点击散点查看对应时间。',
  },
  heat: {
    name: '偏差热力图',
    icon: 'grid',
    help: '每格代表 15 分钟。蓝色为低估，橙色为高估，斜纹表示没有实测。点击格子查看时段。',
  },
  bias: {
    name: '高估与低估',
    icon: 'bias',
    help: '预测减实测，正值为高估，负值为低估。缺测时段不绘制偏差。',
  },
  distribution: {
    name: '误差分布',
    icon: 'distribution',
    help: '按绝对相对误差分组。实测为零或缺测不计入，区间包含下限、不含上限。',
  },
  energy: {
    name: '累计电量偏差',
    icon: 'bolt',
    help: '每个有效时段的功率偏差乘以 0.25 小时再累加。缺测时留空，后续从上一有效累计值继续。',
  },
  coverage: {
    name: '数据覆盖',
    icon: 'layers',
    help: '绿色为有效配对，灰色为缺测或质量异常时仅保留的预测。点击柱子查看该时段。',
  },
  map: { name: '网格地图', icon: 'pin', help: '' },
  districts: {
    name: '各区误差排名',
    icon: 'bars',
    help: '按当前时段每个区有效网格的平均绝对误差排序。点击区名对应的柱子在地图中定位。',
  },
  risk: {
    name: '风险构成',
    icon: 'alert',
    help: '按选定时段的网格风险等级计数。过载优先，排队次之，缺少风险判定依据的网格单列。',
  },
  models: {
    name: '模型对比',
    icon: 'compare',
    help: '只比较各方法共同有效的网格时段。WAPE、MAE 和 RMSE 均越低越好。',
  },
  periods: {
    name: '分时段评估',
    icon: 'clock',
    help: '全日、剔除故障窗口、早高峰和故障窗口分别统计。各时间范围存在重叠，不应直接相加。',
  },
} as const;

export type View = keyof typeof views;
export type AnalysisView = Exclude<View, 'overview' | 'line' | 'bars' | 'heat' | 'map'>;
export const menu: { title: string; items: View[] }[] = [
  { title: '预测结果', items: ['overview', 'line', 'bars', 'scatter'] },
  { title: '误差与质量', items: ['heat', 'bias', 'distribution', 'energy', 'coverage'] },
  { title: '空间与预警', items: ['map', 'districts', 'risk'] },
  { title: '全市评估', items: ['models', 'periods'] },
];
export const isSpatial = (view: View) => ['map', 'districts', 'risk'].includes(view);
export const isEvaluation = (view: View) => view === 'models' || view === 'periods';
