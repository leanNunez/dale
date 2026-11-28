import { describe, expect, it } from "vitest";

import { DEMO, NEWER_DEMO } from "../test/factories";
import { demoViews, needsAcceptance, noticeChanged } from "./pageStates";
import { BLOCKED_CODES, initialState, type ConversationState } from "./reducer";

const demo = (patch: Partial<ConversationState> = {}): ConversationState => ({
  ...initialState,
  demo: { notice: DEMO, noticeAccepted: true },
  ...patch,
});

describe("which state views the page shows (W19, D125)", () => {
  it("shows none in local mode, whatever the state holds (S17.6)", () => {
    const local = {
      ...initialState,
      blocked: "demo_paused" as const,
      turnsBlocked: true,
    };
    expect(demoViews(local)).toEqual([]);
    expect(demoViews({ ...initialState, blocked: "turn_deadline_exceeded" })).toEqual([]);
  });

  it("shows none while nothing blocks", () => {
    expect(demoViews(demo())).toEqual([]);
  });

  it.each(BLOCKED_CODES.filter((code) => code !== "rate_limited"))(
    "shows the view of %s while it is the last answer",
    (code) => {
      expect(demoViews(demo({ blocked: code }))).toEqual([code]);
    },
  );

  it("shows rate_limited on its own for an answer that is no turn and no press", () => {
    expect(demoViews(demo({ blocked: "rate_limited" }))).toEqual(["rate_limited"]);
    expect(demoViews(demo({ blocked: "rate_limited", blockedBy: "create" }))).toEqual([
      "rate_limited",
    ]);
  });

  it("shows the spent press cap instead of the generic rate_limited, and after the next request", () => {
    expect(
      demoViews(demo({ blocked: "rate_limited", blockedBy: "press", pressesBlocked: true })),
    ).toEqual(["presses_blocked"]);
    expect(demoViews(demo({ pressesBlocked: true }))).toEqual(["presses_blocked"]);
  });

  it("shows the spent turn cap from the sticky flag, not from `blocked`", () => {
    expect(demoViews(demo({ turnsBlocked: true }))).toEqual(["turns_blocked"]);
    expect(
      demoViews(demo({ blocked: "rate_limited", blockedBy: "message", turnsBlocked: true })),
    ).toEqual(["turns_blocked"]);
  });

  it("shows the daily limit beside a spent cap when a create or a cancel was the request refused", () => {
    const limited = { blocked: "rate_limited" as const };
    expect(
      demoViews(demo({ ...limited, blockedBy: "create", turnsBlocked: true, pressesBlocked: true })),
    ).toEqual(["turns_blocked", "presses_blocked", "rate_limited"]);
    expect(demoViews(demo({ ...limited, blockedBy: "cancel", pressesBlocked: true }))).toEqual([
      "presses_blocked",
      "rate_limited",
    ]);
  });

  it("leaves out the acceptance refusal for a notice the page cannot show", () => {
    const refused = { blocked: "notice_not_accepted" as const };
    expect(demoViews(demo(refused))).toEqual(["notice_not_accepted"]);
    expect(demoViews(demo({ ...refused, demo: { notice: NEWER_DEMO, noticeAccepted: false } }))).toEqual(
      [],
    );
  });

  it("keeps a cap next to the answer that arrived after it, and both caps together", () => {
    expect(demoViews(demo({ blocked: "demo_paused", turnsBlocked: true }))).toEqual([
      "demo_paused",
      "turns_blocked",
    ]);
    expect(demoViews(demo({ pressesBlocked: true, turnsBlocked: true }))).toEqual([
      "turns_blocked",
      "presses_blocked",
    ]);
  });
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
