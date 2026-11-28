// The one hook that owns a conversation: the reducer plus the calls that feed it (D21). It holds
// no rule of its own; whether a press is possible is decided by `canPressDale` on the state.
import { useEffect, useReducer, useRef, useState } from "react";

import { ClientError, createApi, type Api } from "../api/client";
import { NOTICE, type ResponseEnvelope } from "../contract";
import {
  canPressDale,
  canSendTurn,
  initialState,
  proposalReachable,
  reducer,
  type Action,
  type ConversationState,
} from "./reducer";
import { needsAcceptance, noticeChanged } from "./pageStates";

const defaultApi = createApi();

export function useConversation(api: Api = defaultApi) {
  const [state, dispatch] = useReducer(reducer, initialState);
  // The state after the last action, kept in step with React's: a handler from an older render
  // must decide on what the reducer holds now, not on the state its render closed over.
  const latest = useRef<ConversationState>(initialState);
  // A synchronous latch: two clicks in the same tick must not make two requests, and the
  // reducer's in-flight state only changes on the next render.
  const busy = useRef(false);
  // When the customer's latest action began. One send is one action, even though it may make two
  // requests (a create, then the message), so the page's clock does not restart between them.
  const [startedAt, setStartedAt] = useState<number | null>(null);

  function apply(action: Action): ConversationState {
    latest.current = reducer(latest.current, action);
    dispatch(action);
    return latest.current;
  }

  // On load the page reads what the host is (DD42). Local mode is what the state starts as, so a
  // local host (or one that cannot be read: the host still refuses what demo mode refuses) changes
  // nothing and starts no render. `apply` only reads refs and dispatches.
  useEffect(() => {
    let current = true;
    api
      .readContract()
      .then((contract) => {
        if (current && contract.demo !== null) apply({ type: "contract_received", contract });
      })
      .catch(() => undefined);
    return () => {
      current = false;
    };
  }, [api]);

  // The host's answer `notice_not_accepted` says what this page knows of its notice is stale or
  // was never read (a failed read on load, a redeploy that bumped the version): the page reads the
  // contract again, once for that answer and never while a re-read is in flight, so a host that
  // keeps refusing cannot make a loop. A local host never answers it, so nothing changes there.
  const alive = useRef(true);
  const rereading = useRef(false);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  function readContractAgain() {
    if (rereading.current) return;
    rereading.current = true;
    api
      .readContract()
      .then((contract) => {
        if (alive.current && contract.demo !== null) apply({ type: "contract_received", contract });
      })
      .catch(() => undefined)
      .finally(() => {
        rereading.current = false;
      });
  }

  /** Applies a start and reports whether the reducer took it (it returns the same state if not). */
  function begin(start: Action): boolean {
    const before = latest.current;
    return apply(start) !== before;
  }

  async function call(request: () => Promise<ResponseEnvelope>): Promise<ResponseEnvelope | null> {
    try {
      const envelope = await request();
      apply({ type: "envelope_received", envelope });
      if (envelope.error?.code === "notice_not_accepted") readContractAgain();
      return envelope;
    } catch (error) {
      const failure = error instanceof ClientError ? error.kind : "malformed_response";
      apply({ type: "request_failed", failure });
      return null;
    }
  }

  /**
   * Runs the work only if the reducer accepted its start; a refused start calls nothing and
   * answers false. The work answers whether it reached the result the caller wanted.
   */
  async function exclusive(start: Action, work: () => Promise<boolean>): Promise<boolean> {
    if (busy.current || !begin(start)) return false;
    busy.current = true;
    setStartedAt(Date.now());
    try {
      return await work();
    } finally {
      busy.current = false;
    }
  }

  /**
   * A create carries the notice version the customer accepted: the page's own, the wording it
   * showed (DD42), never the host's. Before the acceptance (or in local mode) it carries nothing,
   * and a demo host refuses it with its own code, which the page shows.
   */
  const create = () =>
    latest.current.demo?.noticeAccepted
      ? api.createConversation(NOTICE.notice_version)
      : api.createConversation();

  const accept = () => void apply({ type: "notice_accepted" });

  const start = () => {
    if (noticeChanged(latest.current)) return; // no wording to accept: no create
    void exclusive({ type: "request_started", kind: "create" }, async () => {
      return (await call(create)) !== null;
    });
  };

  /** Resolves true when the host took the message: the request ended with an envelope and no error. */
  const send = (text: string): Promise<boolean> => {
    const existing = latest.current.conversationId;
    if (existing === null && noticeChanged(latest.current)) return Promise.resolve(false);
    const first: Action =
      existing === null
        ? { type: "request_started", kind: "create" }
        : { type: "request_started", kind: "message", text };
    return exclusive(first, async () => {
      let id = existing;
      if (id === null) {
        id = (await call(create))?.conversation_id ?? null;
        if (id === null || !begin({ type: "request_started", kind: "message", text })) return false;
      }
      const target = id;
      const answer = await call(() => api.sendMessage(target, text));
      return answer !== null && answer.error === null;
    });
  };

  const press = () => {
    const now = latest.current;
    const id = now.conversationId;
    const proposal = now.pendingProposalId;
    if (!canPressDale(now) || id === null || proposal === null) return;
    void exclusive({ type: "request_started", kind: "press" }, async () => {
      return (await call(() => api.press(id, proposal))) !== null;
    });
  };

  const cancel = () => {
    const id = latest.current.conversationId;
    const proposal = latest.current.pendingProposalId;
    if (id === null || proposal === null) return;
    void exclusive({ type: "request_started", kind: "cancel" }, async () => {
      return (await call(() => api.cancel(id, proposal))) !== null;
    });
  };

  return {
    state,
    canPress: canPressDale(state),
    // A message needs a conversation that is not retired and whose turn cap is not spent.
    canSend: canSendTurn(state),
    // Cancel is no press: it needs a proposal on the table, not an unspent press cap.
    canCancel: proposalReachable(state),
    // The accept step is due: the page sends nothing to a demo host that would refuse it (O7).
    needsAcceptance: needsAcceptance(state),
    // The host's notice is not the page's: the page shows a reload request and creates nothing.
    noticeChanged: noticeChanged(state),
    startedAt,
    accept,
    start,
    send,
    press,
    cancel,
  };
}
