import type { ChatProgress } from '@/api/models';

export type FlowCardItem =
  | { type: 'thought'; key: string; data: ChatProgress }
  | { type: 'decision'; key: string; detail: string }
  | { type: 'plan'; key: string; data: ChatProgress }
  | { type: 'route'; key: string; data: ChatProgress }
  | { type: 'sql'; key: string; data: ChatProgress }
  | { type: 'observe'; key: string; data: ChatProgress; reusedFrom?: number }
  | { type: 'result'; key: string; text: string }
  | { type: 'note'; key: string; text: string; failed?: boolean };

export type FlowSection =
  | { key: string; type: 'card'; card: FlowCardItem }
  | {
      key: string;
      type: 'subtask';
      index: number;
      label: string;
      note: string;
      reused: boolean;
      cards: FlowCardItem[];
    };
