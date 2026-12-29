import type { ChatOutput } from '@/api/models';

export const OUTPUT_STATUS_LABELS: Record<ChatOutput['status'], string> = {
  partial: '部分完成', timeout: '超时', rejected: '已拒绝', unsupported: '暂不支持', unverified: '未核验',
  ok: '已完成',
  empty: '无记录',
  unavailable: '不可用',
  out_of_range: '超出范围',
  insufficient: '证据不足',
};
