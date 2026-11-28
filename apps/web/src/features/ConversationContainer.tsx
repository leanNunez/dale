// The only container (D21): it owns the conversation through the hook and hands plain values and
// callbacks to presentational components. It decides nothing about orders; the Dale button's
// state is `canPress`, the reducer's rule, shown as it is. The panels beside the chat show what
// the host sent: the tools, the verifier's stored order and its verdict.
import type { Api } from "../api/client";
import { AcceptNotice } from "../components/AcceptNotice";
import { CancelButton } from "../components/CancelButton";
import { ChatPane } from "../components/ChatPane";
import { Composer } from "../components/Composer";
import { ConversationReference } from "../components/ConversationReference";
import { DaleButton } from "../components/DaleButton";
import { Notice } from "../components/Notice";
import { NoticeBanner } from "../components/NoticeBanner";
import { OrderPanel } from "../components/OrderPanel";
import { PendingStatus } from "../components/PendingStatus";
import { TracePanel } from "../components/TracePanel";
import { VerdictPanel } from "../components/VerdictPanel";
import { es } from "../i18n/es";
import { type ConversationState } from "../state/reducer";
import { useConversation } from "../state/useConversation";

/** The error to show above the composer, or null when the chat already shows it as a notice. */
function errorText(state: ConversationState): string | null {
  const error = state.error;
  if (error === null) return null;
  const last = state.chat.at(-1);
  if (
    last?.kind === "event" &&
    (last.event.type === "SystemNotice" || last.event.type === "OrderRejected") &&
    last.event.data.code === error.code
  ) {
    return null;
  }
  if (error.code === "conversation_not_found") return es.errors.conversation_not_found;
  if (error.message !== null) return error.message;
  return error.code === "network_error" || error.code === "malformed_response"
    ? es.errors[error.code]
    : es.errors.fallback;
}

export function ConversationContainer({ api }: { api?: Api }) {
  const conversation = useConversation(api);
  const { state, canPress, canCancel, canSend, needsAcceptance, noticeChanged, startedAt } =
    conversation;
  const { accept, start, send, press, cancel } = conversation;
  const waiting = state.inFlight !== "none";
  const error = errorText(state);
  // Neither the accept step (which comes first) nor a notice the page did not show takes a create.
  const held = needsAcceptance || noticeChanged;
  const offered = !canSend && !held;

  return (
    <>
      {state.demo !== null && <NoticeBanner retentionDays={state.demo.notice.retention_days} />}
      <div className="grid gap-6 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <section aria-labelledby="chat-title" className="flex flex-col gap-4">
          <h2 id="chat-title" className="text-lg font-semibold">
            {es.chat.title}
          </h2>
          {state.demo !== null && state.conversationId !== null && (
            <ConversationReference conversationId={state.conversationId} />
          )}
          <ChatPane
            chat={state.chat}
            pendingProposalId={state.pendingProposalId}
            cancelledProposalIds={state.cancelledProposalIds}
          />
          {state.inFlight !== "none" && startedAt !== null && (
            <PendingStatus kind={state.inFlight} since={startedAt} />
          )}
          {error !== null && (
            <Notice kind="error" message={error}>
              {offered && (
                <button
                  type="button"
                  disabled={waiting}
                  onClick={start}
                  className="mt-2 rounded-lg border-2 border-red-950 bg-white px-3 py-2 font-semibold text-red-950 hover:bg-red-100 focus-visible:outline-4 focus-visible:outline-offset-2 focus-visible:outline-red-950 active:bg-red-200 disabled:cursor-not-allowed disabled:border-dashed disabled:border-slate-500 disabled:bg-slate-200 disabled:text-slate-700"
                >
                  {es.newConversation}
                </button>
              )}
            </Notice>
          )}
          {noticeChanged && <Notice kind="notice" message={es.noticeChanged} />}
          {needsAcceptance && <AcceptNotice disabled={waiting} onAccept={accept} />}
          {/* A retired conversation, or one whose turn cap is spent, takes no more messages: only
              "start a new one" leaves this state; so does the accept step, until it is pressed. */}
          <Composer disabled={waiting || !canSend || held} onSend={send} />
          <div className="flex flex-wrap items-start gap-4">
            <DaleButton
              enabled={canPress}
              busy={waiting && state.pendingProposalId !== null}
              onPress={press}
            />
            {/* Dale needs a proposal on the table and an unspent press cap; cancel needs the proposal. */}
            <CancelButton enabled={canCancel} onCancel={cancel} />
          </div>
        </section>
        {/* The three panels: what the agent used, the order as the database holds it, the verdict. */}
        <div className="flex flex-col gap-4">
          <TracePanel trace={state.trace} />
          <OrderPanel verdicts={state.verdicts} chat={state.chat} />
          <VerdictPanel verdicts={state.verdicts} chat={state.chat} trace={state.trace} />
        </div>
      </div>
    </>
  );
}
