// What the demo page shows of the state, as plain rules: whether the accept step is due and
// whether the notice is one the page can show. Presentational components render what these say
// and decide nothing.
import { NOTICE } from "../contract";
import { canSendTurn, type ConversationState } from "./reducer";

/**
 * Whether the host's notice is not the one this build of the page shows (an open tab outlives a
 * redeploy). The wording the customer reads is bundled in the page, so a version it does not
 * carry is one the customer was never shown: the page asks for a reload and sends no create.
 */
export function noticeChanged(state: ConversationState): boolean {
  return state.demo !== null && state.demo.notice.notice_version !== NOTICE.notice_version;
}

/**
 * Whether the accept step is due: a demo host whose notice the customer has not accepted, and
 * no usable conversation for it to apply to (a conversation that takes messages does not need it
 * again; none yet, one the page retired, or one whose turn cap is spent does, since the next
 * create asks for it). Never for a notice the page cannot show: nothing there can be accepted.
 */
export function needsAcceptance(state: ConversationState): boolean {
  const { demo } = state;
  return (
    demo !== null &&
    !demo.noticeAccepted &&
    !noticeChanged(state) &&
    (state.conversationId === null || !canSendTurn(state))
  );
}
