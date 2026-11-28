import { describe, expect, it } from "vitest";

import { DEMO, NEWER_DEMO } from "../test/factories";
import { noticeChanged, needsAcceptance } from "./pageStates";
import { initialState, type ConversationState } from "./reducer";

const demo = (patch: Partial<ConversationState> = {}): ConversationState => ({
  ...initialState,
  demo: { notice: DEMO, noticeAccepted: true },
  ...patch,
});

describe("the accept step (O7)", () => {
  it("is needed in demo mode until the notice is accepted, and never in local mode", () => {
    expect(needsAcceptance(initialState)).toBe(false);
    const fresh = {
      ...initialState,
      demo: { notice: DEMO, noticeAccepted: false },
    };
    expect(needsAcceptance(fresh)).toBe(true);
    expect(needsAcceptance(demo())).toBe(false);
  });

  it("is not needed by a live conversation, but is by a retired one the next create replaces", () => {
    const refused = {
      ...initialState,
      demo: { notice: DEMO, noticeAccepted: false },
    };
    expect(needsAcceptance({ ...refused, conversationId: "c-1" })).toBe(false);
    expect(
      needsAcceptance({
        ...refused,
        conversationId: "c-1",
        conversationGone: true,
      }),
    ).toBe(true);
  });

  it("is needed again under a spent turn cap, and not for a notice the page cannot show", () => {
    const refused = { ...initialState, conversationId: "c-1", turnsBlocked: true };
    const unaccepted = { notice: DEMO, noticeAccepted: false };
    expect(needsAcceptance({ ...refused, demo: unaccepted })).toBe(true);
    expect(needsAcceptance({ ...refused, demo: { notice: DEMO, noticeAccepted: true } })).toBe(
      false,
    );
    expect(needsAcceptance({ ...refused, demo: { ...unaccepted, notice: NEWER_DEMO } })).toBe(
      false,
    );
  });
});

describe("the notice the page shows against the host's (DD42)", () => {
  it("is changed only when a demo host's version is not this build's", () => {
    expect(noticeChanged(demo())).toBe(false);
    expect(noticeChanged(demo({ demo: { notice: NEWER_DEMO, noticeAccepted: false } }))).toBe(true);
    expect(noticeChanged(initialState)).toBe(false);
  });
});
