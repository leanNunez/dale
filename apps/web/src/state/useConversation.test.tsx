import { act, renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ClientError } from "../api/client";
import { NOTICE } from "../contract";
import {
  CONVERSATION,
  DEMO,
  NEWER_DEMO,
  OTHER_CONVERSATION,
  PROPOSAL_A,
  assistantText,
  contractInfo,
  envelope,
  failure,
  summary,
} from "../test/factories";
import { fakeApi } from "../test/fakeApi";
import { initialState } from "./reducer";
import { useConversation } from "./useConversation";

async function withSummaryShown() {
  const fake = fakeApi();
  const hook = renderHook(() => useConversation(fake.api));
  act(() => hook.result.current.start());
  await fake.release(envelope());
  act(() => void hook.result.current.send("dos bolsas de harina"));
  await fake.release(
    envelope({ events: [assistantText(1), summary(2)], pending_proposal_id: PROPOSAL_A }),
  );
  return { ...fake, hook };
}

describe("useConversation", () => {
  it("creates a conversation and holds the page in flight until the host answers", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    act(() => result.current.start());
    expect(result.current.state.inFlight).toBe("create");

    await release(envelope());
    expect(result.current.state.inFlight).toBe("none");
    expect(result.current.state.conversationId).toBe(CONVERSATION);
  });

  it("starts a new conversation over the one it had and is free once the host answers", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    act(() => result.current.start());
    await release(envelope({ events: [assistantText(1)] }));

    act(() => result.current.start());
    expect(result.current.state.inFlight).toBe("create");
    await release(envelope({ conversation_id: OTHER_CONVERSATION }));
    expect(result.current.state.inFlight).toBe("none");
    expect(result.current.state.conversationId).toBe(OTHER_CONVERSATION);
    expect(result.current.state.chat).toEqual([]);
  });

  it("sends a message once even if it is called again while the first is in flight", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    act(() => result.current.start());
    await release(envelope());

    act(() => {
      void result.current.send("hola");
      void result.current.send("hola otra vez");
    });
    expect(api.sendMessage).toHaveBeenCalledTimes(1);
    expect(api.sendMessage).toHaveBeenCalledWith(CONVERSATION, "hola");
    expect(result.current.state.inFlight).toBe("message");
    await release(envelope({ events: [assistantText(1, "Hola")] }));
    expect(result.current.state.chat.map((line) => line.kind)).toEqual(["customer", "event"]);
  });

  it("creates the conversation first when a message is sent before one exists", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    act(() => void result.current.send("hola"));
    expect(api.createConversation).toHaveBeenCalledTimes(1);
    expect(api.sendMessage).not.toHaveBeenCalled();

    expect(result.current.state.inFlight).toBe("create");

    await release(envelope());
    expect(api.sendMessage).toHaveBeenCalledWith(CONVERSATION, "hola");
    expect(result.current.state.inFlight).toBe("message");
    expect(result.current.state.chat).toEqual([{ kind: "customer", id: 0, text: "hola" }]);
  });

  it("stops after a failed create and sends no message", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    act(() => void result.current.send("hola"));
    await release(new ClientError("network", null));
    expect(api.sendMessage).not.toHaveBeenCalled();
    expect(result.current.state.inFlight).toBe("none");
    expect(result.current.state.error?.code).toBe("network_error");
  });

  it("presses only the pending proposal it rendered, and only once while the press is in flight", async () => {
    const { api, release, hook } = await withSummaryShown();
    expect(hook.result.current.canPress).toBe(true);

    act(() => {
      hook.result.current.press();
      hook.result.current.press();
    });
    expect(api.press).toHaveBeenCalledTimes(1);
    expect(api.press).toHaveBeenCalledWith(CONVERSATION, PROPOSAL_A);
    expect(hook.result.current.canPress).toBe(false);

    await release(envelope({ events: [], seq: 2, pending_proposal_id: null }));
    expect(hook.result.current.canPress).toBe(false);
  });

  it("does not press when there is no pending proposal", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    act(() => result.current.start());
    await release(envelope());
    act(() => result.current.press());
    expect(api.press).not.toHaveBeenCalled();
  });

  it("presses nothing from a render that predates a cancel the host already answered", async () => {
    const { api, release, hook } = await withSummaryShown();
    const stalePress = hook.result.current.press; // closed over pending A with nothing in flight
    act(() => hook.result.current.cancel());
    await release(envelope({ events: [], seq: 2, pending_proposal_id: null }));

    act(() => stalePress());
    expect(api.press).not.toHaveBeenCalled();
    expect(hook.result.current.state.inFlight).toBe("none");
  });

  it("sends nothing from a render that predates a request still in flight", async () => {
    const { api, hook } = await withSummaryShown();
    const staleCancel = hook.result.current.cancel;
    act(() => hook.result.current.press());
    act(() => staleCancel());
    expect(api.press).toHaveBeenCalledTimes(1);
    expect(api.cancel).not.toHaveBeenCalled();
  });

  it("cancels the pending proposal without a confirm call", async () => {
    const { api, release, hook } = await withSummaryShown();
    act(() => hook.result.current.cancel());
    expect(api.cancel).toHaveBeenCalledWith(CONVERSATION, PROPOSAL_A);
    expect(api.press).not.toHaveBeenCalled();
    await release(envelope({ events: [], seq: 2, pending_proposal_id: null }));
    expect(hook.result.current.state.pendingProposalId).toBeNull();
  });

  it("reports a request that failed and lets the customer try again", async () => {
    const { api, release, hook } = await withSummaryShown();
    act(() => hook.result.current.press());
    await release(new ClientError("network", null));
    expect(hook.result.current.state.error?.code).toBe("network_error");
    expect(hook.result.current.canPress).toBe(true);

    act(() => hook.result.current.press());
    expect(api.press).toHaveBeenCalledTimes(2);
  });

  it("treats an unexpected throw as a malformed reply", async () => {
    const { release, hook } = await withSummaryShown();
    act(() => hook.result.current.press());
    await release(new Error("boom"));
    expect(hook.result.current.state.error?.code).toBe("malformed_response");
  });
});

describe("reading the contract again when the host refuses the notice (DD42)", () => {
  const settle = () => act(async () => void (await Promise.resolve()));
  const refusal = () => failure("notice_not_accepted", { conversation_id: null });

  it("reads once more when a create is refused after a failed read on load", async () => {
    const { api, release } = fakeApi();
    api.readContract.mockRejectedValueOnce(new ClientError("network", null));
    api.readContract.mockResolvedValue(contractInfo(DEMO));
    const { result } = renderHook(() => useConversation(api));
    await settle();
    expect(result.current.state.demo).toBeNull();

    act(() => result.current.start());
    await release(refusal());
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(2);
    expect(result.current.state.demo).toEqual({ notice: DEMO, noticeAccepted: false });
    expect(result.current.state.error?.code).toBe("notice_not_accepted");
  });

  it("takes the new notice version, and asks for its acceptance again, after a redeploy", async () => {
    const { api, release } = fakeApi();
    api.readContract.mockResolvedValueOnce(contractInfo(DEMO));
    const next = { ...DEMO, notice_version: DEMO.notice_version + 1 };
    api.readContract.mockResolvedValue(contractInfo(next));
    const { result } = renderHook(() => useConversation(api));
    await settle();

    act(() => result.current.start());
    await release(refusal());
    await settle();
    expect(result.current.state.demo).toEqual({ notice: next, noticeAccepted: false });
  });

  it("reads once per refusal, never in a loop", async () => {
    const { api, release } = fakeApi();
    api.readContract.mockResolvedValue(contractInfo(DEMO));
    const { result } = renderHook(() => useConversation(api));
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(1);

    act(() => result.current.start());
    await release(refusal());
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(2);

    act(() => result.current.start());
    await release(refusal());
    await settle();
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(3);
  });

  it("reads nothing more for a refusal that arrives while a re-read is in flight", async () => {
    const { api, release } = fakeApi();
    api.readContract.mockResolvedValueOnce(contractInfo(DEMO));
    let answer: (value: ReturnType<typeof contractInfo>) => void = () => undefined;
    api.readContract.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    const { result } = renderHook(() => useConversation(api));
    await settle();

    act(() => result.current.start());
    await release(refusal());
    expect(api.readContract).toHaveBeenCalledTimes(2);
    act(() => result.current.start());
    await release(refusal());
    expect(api.readContract).toHaveBeenCalledTimes(2);

    await act(async () => answer(contractInfo(DEMO)));
    expect(api.readContract).toHaveBeenCalledTimes(2);
  });

  it("keeps the state when the re-read fails, and reads again only at the next refusal", async () => {
    const { api, release } = fakeApi();
    api.readContract.mockResolvedValueOnce(contractInfo(DEMO));
    api.readContract.mockRejectedValueOnce(new ClientError("network", null));
    api.readContract.mockResolvedValue(contractInfo(DEMO));
    const { result } = renderHook(() => useConversation(api));
    await settle();

    act(() => result.current.start());
    await release(refusal());
    await settle();
    expect(result.current.state.demo?.notice).toEqual(DEMO);
    expect(result.current.state.error?.code).toBe("notice_not_accepted");
    expect(api.readContract).toHaveBeenCalledTimes(2);

    act(() => result.current.start());
    await release(refusal());
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(3);
  });

  it("reads nothing more for any other answer, in local mode", async () => {
    const { api, release } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    await settle();

    act(() => result.current.start());
    await release(envelope({ events: [assistantText(1)] }));
    act(() => void result.current.send("hola"));
    await release(failure("demo_paused", { seq: 1 }));
    act(() => void result.current.send("hola"));
    await release(failure("turn_deadline_exceeded", { seq: 1 }));
    act(() => void result.current.send("hola"));
    await release(failure("rate_limited", { seq: 1 }));
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(1);
  });
});

describe("reading the contract on load (DD42)", () => {
  const settle = () => act(async () => void (await Promise.resolve()));

  it("reads the contract once, with no request of the conversation", async () => {
    const { api } = fakeApi();
    renderHook(() => useConversation(api));
    await settle();
    expect(api.readContract).toHaveBeenCalledTimes(1);
    expect(api.createConversation).not.toHaveBeenCalled();
  });

  it("sets the notice state from the demo field", async () => {
    const { api } = fakeApi();
    api.readContract.mockResolvedValue(contractInfo(DEMO));
    const { result } = renderHook(() => useConversation(api));
    await settle();
    expect(result.current.state.demo).toEqual({ notice: DEMO, noticeAccepted: false });
    expect(result.current.state.inFlight).toBe("none");
  });

  it("stays the v0.2 page, state untouched, when the host is local", async () => {
    const { api } = fakeApi();
    const { result } = renderHook(() => useConversation(api));
    await settle();
    expect(result.current.state).toBe(initialState);
  });

  it("stays the v0.2 page, with no error shown, when the contract cannot be read", async () => {
    const { api } = fakeApi();
    api.readContract.mockRejectedValue(new ClientError("network", null));
    const { result } = renderHook(() => useConversation(api));
    await settle();
    expect(result.current.state).toBe(initialState);
  });

  it("keeps a conversation's state when the contract arrives after a create", async () => {
    const { api, release } = fakeApi();
    let answer: (value: ReturnType<typeof contractInfo>) => void = () => undefined;
    api.readContract.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    const { result } = renderHook(() => useConversation(api));
    act(() => result.current.start());
    await release(envelope({ events: [assistantText(1)] }));
    await act(async () => answer(contractInfo(DEMO)));
    expect(result.current.state.demo?.notice).toEqual(DEMO);
    expect(result.current.state.chat).toHaveLength(1);
    expect(result.current.state.conversationId).toBe(CONVERSATION);
  });
});

describe("a press the host answers rate_limited (S3.8)", () => {
  it("disables the Dale button for good and leaves cancel, with its own blocked state", async () => {
    const { release, hook, api } = await withSummaryShown();
    act(() => hook.result.current.press());
    await release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    expect(hook.result.current.state.blocked).toBe("rate_limited");
    expect(hook.result.current.canPress).toBe(false);
    expect(hook.result.current.canCancel).toBe(true);

    act(() => hook.result.current.press());
    expect(api.press).toHaveBeenCalledTimes(1);
  });
});

describe("a turn the host answers rate_limited (S3.8)", () => {
  it("stops the composer for good and still lets Dale and cancel work", async () => {
    const { release, hook, api } = await withSummaryShown();
    expect(hook.result.current.canSend).toBe(true);
    act(() => void hook.result.current.send("otra cosa"));
    await release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    expect(hook.result.current.state.blocked).toBe("rate_limited");
    expect(hook.result.current.canSend).toBe(false);
    expect(hook.result.current.canPress).toBe(true);
    expect(hook.result.current.canCancel).toBe(true);

    act(() => void hook.result.current.send("y otra más"));
    expect(api.sendMessage).toHaveBeenCalledTimes(2);
    expect(hook.result.current.state.inFlight).toBe("none");
  });

  it("frees the composer when a create opens another conversation", async () => {
    const { release, hook } = await withSummaryShown();
    act(() => void hook.result.current.send("otra cosa"));
    await release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    act(() => hook.result.current.start());
    await release(envelope({ conversation_id: OTHER_CONVERSATION }));
    expect(hook.result.current.canSend).toBe(true);
  });
});

describe("the accept step sends the accepted notice version on create (O7, S7.2)", () => {
  const settle = () => act(async () => void (await Promise.resolve()));
  async function onDemoHost() {
    const fake = fakeApi();
    fake.api.readContract.mockResolvedValue(contractInfo(DEMO));
    const hook = renderHook(() => useConversation(fake.api));
    await settle();
    return { ...fake, hook };
  }

  it("needs the acceptance in demo mode, and in local mode never", async () => {
    const { hook } = await onDemoHost();
    expect(hook.result.current.needsAcceptance).toBe(true);
    const local = renderHook(() => useConversation(fakeApi().api));
    expect(local.result.current.needsAcceptance).toBe(false);
  });

  it("creates with no version before the acceptance, so the host's own refusal decides", async () => {
    const { api, hook } = await onDemoHost();
    act(() => hook.result.current.start());
    expect(api.createConversation).toHaveBeenCalledExactlyOnceWith();
  });

  it("creates with the version once the customer accepts, from start and from the first send", async () => {
    const { api, release, hook } = await onDemoHost();
    act(() => hook.result.current.accept());
    expect(hook.result.current.needsAcceptance).toBe(false);

    act(() => hook.result.current.start());
    expect(api.createConversation).toHaveBeenLastCalledWith(DEMO.notice_version);
    await release(envelope());

    act(() => hook.result.current.start());
    await release(envelope({ conversation_id: OTHER_CONVERSATION }));
    expect(api.createConversation).toHaveBeenCalledTimes(2);
    expect(api.createConversation).toHaveBeenLastCalledWith(DEMO.notice_version);
  });

  it("sends the version with the create that a first message opens", async () => {
    const { api, hook } = await onDemoHost();
    act(() => hook.result.current.accept());
    act(() => void hook.result.current.send("hola"));
    expect(api.createConversation).toHaveBeenCalledExactlyOnceWith(DEMO.notice_version);
  });

  it("sends the notice version this page shows, never one it did not show (DD42)", async () => {
    const { api, hook } = await onDemoHost();
    act(() => hook.result.current.accept());
    act(() => hook.result.current.start());
    expect(api.createConversation).toHaveBeenCalledExactlyOnceWith(NOTICE.notice_version);
  });

  it("sends no create to a host whose notice is not the one this page shows, at load or after a redeploy", async () => {
    const { api, release, hook } = await onDemoHost();
    api.readContract.mockResolvedValue(contractInfo(NEWER_DEMO));
    act(() => hook.result.current.accept());
    act(() => hook.result.current.start());
    await release(failure("notice_not_accepted", { conversation_id: null }));
    await settle();
    expect(hook.result.current.noticeChanged).toBe(true);
    act(() => hook.result.current.accept());
    act(() => hook.result.current.start());
    act(() => void hook.result.current.send("hola"));
    expect(api.createConversation).toHaveBeenCalledTimes(1);
  });

  it("asks for the acceptance again under a spent turn cap instead of looping the refusal", async () => {
    const { api, release, hook } = await onDemoHost();
    act(() => hook.result.current.accept());
    act(() => hook.result.current.start());
    await release(envelope());
    act(() => void hook.result.current.send("hola"));
    await release(failure("rate_limited", { seq: 1 }));
    act(() => hook.result.current.start());
    await release(failure("notice_not_accepted", { conversation_id: null }));
    await settle();
    expect(hook.result.current.needsAcceptance).toBe(true);

    act(() => hook.result.current.accept());
    act(() => hook.result.current.start());
    expect(api.createConversation.mock.calls).toEqual([
      [NOTICE.notice_version],
      [NOTICE.notice_version],
      [NOTICE.notice_version],
    ]);
  });

  it("does nothing on accept in local mode", () => {
    const { result } = renderHook(() => useConversation(fakeApi().api));
    act(() => result.current.accept());
    expect(result.current.state).toBe(initialState);
  });
});
