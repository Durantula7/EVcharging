import type { ChatTurnRequest } from '../src/api/models';

const request = { contract_version: 2, session_id: 's', message: '补查' } as const;
const followup = { turn_id: 'prior', choice_id: 'retry' };
const confirmed = { ...request, followup, client_turn_id: 'new-turn' } satisfies ChatTurnRequest;

// @ts-expect-error Followup always starts a new turn.
const missingId: ChatTurnRequest = { ...request, followup };
// @ts-expect-error Free text cannot replace a server-provided choice.
const freeText: ChatTurnRequest = { ...confirmed, followup: { turn_id: 'prior', text: '任意范围' } };
// @ts-expect-error A new turn must not overwrite the previous one.
const sameTurn: ChatTurnRequest = { ...confirmed, resume: followup };
// @ts-expect-error The confirmed target cannot be changed by an unrelated focus.
const otherFocus: ChatTurnRequest = { ...confirmed, focus_ref: { turn_id: 'other', result_id: 'x' } };
