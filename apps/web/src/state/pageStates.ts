// What the demo page shows of the state, as plain rules: which state views, whether the accept
// step is due and whether the notice is one the page can show. Presentational components render
// what these say and decide nothing.
import { NOTICE } from "../contract";
import { canSendTurn, type BlockedCode, type ConversationState } from "./reducer";

/** One state view: a demo code, or a spent cap (which has no code of its own once it is spent). */
export type DemoViewKind = BlockedCode | "presses_blocked" | "turns_blocked";

/**
 * Whether the host's notice is not the one this build of the page shows (an open tab outlives a
 * redeploy). The wording the customer reads is bundled in the page, so a version it does not
 * carry is one the customer was never shown: the page asks for a reload and sends no create.
 */
export function noticeChanged(state: ConversationState): boolean {
  return state.demo !== null && state.demo.notice.notice_version !== NOTICE.notice_version;
}

/**
 * The state views to show, in order. Only in demo mode (W19): a local host can answer
 * `turn_deadline_exceeded` too, and its page keeps the v0.2 rendering. A cap shows from its sticky
 * flag (D125), not from `blocked`, which ends with the next request. A `rate_limited` shows as the
 * plain daily-limit state unless a press or a message was the request it answered (that one is the
 * cap), so a create or a cancel refused beside a spent cap shows both. A refusal for the notice
 * is left out when the notice is one the page cannot show: the reload request says it.
 */
export function demoViews(state: ConversationState): DemoViewKind[] {
  if (state.demo === null) return [];
  const views: DemoViewKind[] = [];
  const { blocked, blockedBy } = state;
  const refused = blocked === "notice_not_accepted" && noticeChanged(state);
  if (blocked !== null && blocked !== "rate_limited" && !refused) views.push(blocked);
  if (state.turnsBlocked) views.push("turns_blocked");
  if (state.pressesBlocked) views.push("presses_blocked");
  if (blocked === "rate_limited" && blockedBy !== "press" && blockedBy !== "message") {
    views.push("rate_limited");
  }
  return views;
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
