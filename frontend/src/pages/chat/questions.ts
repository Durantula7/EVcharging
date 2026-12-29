export const questions = [
  { icon: 'realtime', label: '负荷趋势', text: '全市全天充电负荷曲线' },
  { icon: 'bars', label: '区域排名', text: '日充电量最高的五个区是哪些？' },
  { icon: 'plug', label: '设施规模', text: '上海市有多少根充电桩？' },
  { icon: 'pin', label: '网格点查', text: '网格 125_120 在 18 点的充电负荷是多少？' },
];

export const topicQuestions = [
  { key: 'fault_window', icon: 'alert', label: '故障窗口诊断', text: '9月7日傍晚故障窗口全市负荷为什么异常？' },
  { key: 'data_quality', icon: 'database', label: '缺测质量诊断', text: '数据缺测情况如何？' },
  { key: 'supply_gap', icon: 'layers', label: '供需缺口选址', text: '哪里最该扩容？' },
  {
    key: 'realtime_risk',
    icon: 'forecast',
    label: '实时偏差与风险',
    text: '最新完整窗口比前五天同期怎样？下个时段有过载风险吗？',
  },
];
