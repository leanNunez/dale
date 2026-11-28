// The page in demo mode: the notice banner, the accept step, the state of each demo code, the
// conversation reference and the tool trace (W19, O7, O9). Local mode is the v0.2 page.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { es } from "../i18n/es";
import { BLOCKED_CODES } from "../state/reducer";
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
  toolCalled,
} from "../test/factories";
import { fakeApi } from "../test/fakeApi";
import { ConversationContainer } from "./ConversationContainer";

const field = () => screen.getByLabelText(es.composer.label) as HTMLTextAreaElement;
const sendButton = () => screen.getByRole("button", { name: es.composer.send });
const dale = () => screen.getByRole("button", { name: es.dale.label });
const accept = () => screen.getByRole("button", { name: es.accept.button });
const privacyName = `${es.banner.link} ${es.banner.newTab}`;
const offerButton = () => screen.getByRole("button", { name: es.newConversation });
const offer = () => screen.queryAllByRole("button", { name: es.newConversation });

/** The page against a demo host, once its contract has been read. */
async function demoPage() {
  const fake = fakeApi();
  fake.api.readContract.mockResolvedValue(contractInfo(DEMO));
  render(<ConversationContainer api={fake.api} />);
  await screen.findByRole("link", { name: privacyName });
  return fake;
}

function say(text = "dos harinas") {
  fireEvent.change(field(), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: es.composer.send }));
}

/** An accepted demo conversation with a proposal on the table. */
async function withProposal() {
  const fake = await demoPage();
  fireEvent.click(accept());
  say();
  await fake.release(envelope());
  await fake.release(
    envelope({
      events: [assistantText(1), summary(2)],
      pending_proposal_id: PROPOSAL_A,
    }),
  );
  return fake;
}

describe("the notice banner (O7, S7.1)", () => {
  it("shows in demo mode with the retention and a real link to the privacy page", async () => {
    await demoPage();
    const banner = screen.getByRole("complementary", { name: es.banner.label });
    expect(banner.textContent).toContain(es.banner.text(DEMO.retention_days));
    const link = within(banner).getByRole("link", { name: privacyName });
    expect(link.getAttribute("href")).toBe("/privacidad");
  });

  it("says the retention in the singular for one day", async () => {
    const fake = fakeApi();
    fake.api.readContract.mockResolvedValue(contractInfo({ ...DEMO, retention_days: 1 }));
    render(<ConversationContainer api={fake.api} />);
    await screen.findByRole("link", { name: privacyName });
    expect(screen.getByText(/1 día(?!s)/)).toBeTruthy();
  });

  it.each(BLOCKED_CODES)("stays visible when the page is in the %s state", async (code) => {
    const fake = await demoPage();
    fireEvent.click(accept());
    say();
    await fake.release(failure(code, { conversation_id: null }));
    expect(screen.getByRole("link", { name: privacyName })).toBeTruthy();
  });

  it("is not on a local page, which has no accept step, reference or state view", async () => {
    const fake = fakeApi();
    render(<ConversationContainer api={fake.api} />);
    await act(async () => void (await Promise.resolve()));
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.queryByRole("button", { name: es.accept.button })).toBeNull();
    fireEvent.change(field(), { target: { value: "hola" } });
    expect(sendButton()).toHaveProperty("disabled", false);
  });
});

describe("the accept step (O7, S7.2)", () => {
  it("holds the composer until the customer accepts, with a real button", async () => {
    const fake = await demoPage();
    fireEvent.change(field(), { target: { value: "hola" } });
    expect(sendButton()).toHaveProperty("disabled", true);
    expect(accept().tagName).toBe("BUTTON");
    fireEvent.click(accept());
    expect(screen.queryByRole("button", { name: es.accept.button })).toBeNull();
    expect(sendButton()).toHaveProperty("disabled", false);
    say();
    expect(fake.api.createConversation).toHaveBeenCalledExactlyOnceWith(DEMO.notice_version);
  });

  it("asks again when the host refuses, and does not offer a new conversation meanwhile", async () => {
    const fake = await demoPage();
    fireEvent.click(accept());
    say();
    await fake.release(failure("notice_not_accepted", { conversation_id: null }));
    expect(screen.getByText(es.demoStates.notice_not_accepted.title)).toBeTruthy();
    expect(accept()).toBeTruthy();
    expect(offer()).toHaveLength(0);
  });
});

describe("a notice the page did not show (O7, DD42)", () => {
  it("asks for a reload, offers no accept step and sends no create", async () => {
    const fake = fakeApi();
    fake.api.readContract.mockResolvedValue(contractInfo(NEWER_DEMO));
    render(<ConversationContainer api={fake.api} />);
    await screen.findByRole("link", { name: privacyName });
    expect(screen.getByText(es.noticeChanged)).toBeTruthy();
    expect(screen.queryByRole("button", { name: es.accept.button })).toBeNull();
    expect(offer()).toHaveLength(0);
    say();
    expect(fake.api.createConversation).not.toHaveBeenCalled();
  });

});

describe("each demo code shows its own Spanish state as text (W19, S19.1)", () => {
  it.each(BLOCKED_CODES.filter((code) => code !== "demo_reset"))(
    "shows %s once, and not the host's own text beside it",
    async (code) => {
      const fake = await demoPage();
      fireEvent.click(accept());
      say();
      await fake.release(failure(code, { conversation_id: null }));
      const alert = screen.getByRole("alert");
      expect(alert.textContent).toContain(es.demoStates[code].title);
      expect(alert.textContent).toContain(es.demoStates[code].text);
      expect(screen.queryByText("Mensaje fijo")).toBeNull();
    },
  );

  it("keeps a local host's turn_deadline_exceeded as v0.2 shows it", async () => {
    const fake = fakeApi();
    render(<ConversationContainer api={fake.api} />);
    say();
    await fake.release(envelope());
    await fake.release(failure("turn_deadline_exceeded"));
    expect(screen.getByRole("alert").textContent).toContain("Mensaje fijo");
    expect(screen.queryByText(es.demoStates.turn_deadline_exceeded.title)).toBeNull();
  });
});

describe("a cap shows from its sticky flag (D125)", () => {
  it("shows the spent press cap, which the next request does not clear", async () => {
    const fake = await withProposal();
    fireEvent.click(dale());
    await fake.release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    expect(screen.getByRole("status").textContent).toContain(es.demoStates.presses_blocked.title);
    expect(screen.queryByText(es.demoStates.rate_limited.title)).toBeNull();

    say("otra cosa");
    await fake.release(envelope({ seq: 3, pending_proposal_id: PROPOSAL_A }));
    expect(screen.getByText(es.demoStates.presses_blocked.title)).toBeTruthy();
    expect(dale()).toHaveProperty("disabled", true);
  });

  it("shows the spent turn cap with one new-conversation offer, which clears it", async () => {
    const fake = await withProposal();
    say("otra cosa");
    await fake.release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    expect(screen.getByText(es.demoStates.turns_blocked.title)).toBeTruthy();
    expect(offer()).toHaveLength(1);

    // A request that fails afterwards leaves the cap in view, and still one offer.
    fireEvent.click(offerButton());
    await fake.release(new Error("boom"));
    expect(screen.getByText(es.demoStates.turns_blocked.title)).toBeTruthy();
    expect(offer()).toHaveLength(1);

    fireEvent.click(offerButton());
    expect(fake.api.createConversation).toHaveBeenLastCalledWith(DEMO.notice_version);
    await fake.release(envelope({ conversation_id: OTHER_CONVERSATION }));
    expect(screen.queryByText(es.demoStates.turns_blocked.title)).toBeNull();
    expect(offer()).toHaveLength(0);
  });
});

describe("a spent cap is a persistent status, a refusal an alert (W19)", () => {
  const roleOf = (title: string) => screen.getByText(title).closest("[role]")?.getAttribute("role");

  it("announces both caps politely and a transient refusal at once", async () => {
    const fake = await withProposal();
    say("otra cosa");
    await fake.release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    fireEvent.click(offerButton());
    await fake.release(failure("demo_busy", { conversation_id: null }));
    expect(roleOf(es.demoStates.turns_blocked.title)).toBe("status");
    expect(roleOf(es.demoStates.demo_busy.title)).toBe("alert");
  });

  it("shows the daily limit beside a spent cap when a create is the request refused", async () => {
    const fake = await withProposal();
    say("otra cosa");
    await fake.release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    fireEvent.click(offerButton());
    await fake.release(failure("rate_limited", { conversation_id: null }));
    expect(screen.getByText(es.demoStates.turns_blocked.title)).toBeTruthy();
    expect(screen.getByText(es.demoStates.rate_limited.title)).toBeTruthy();
    expect(offer()).toHaveLength(1);
  });
});

describe("after demo_reset (S19.2)", () => {
  async function reset() {
    const fake = await withProposal();
    fireEvent.click(dale());
    await fake.release(
      failure("demo_reset", {
        conversation_id: null,
        pending_proposal_id: null,
      }),
    );
    return fake;
  }

  it("disables Dale, withdraws the old proposal and offers a new conversation", async () => {
    await reset();
    const alert = screen.getByRole("alert");
    expect(alert.textContent).toContain(es.demoStates.demo_reset.title);
    expect(alert.textContent).toContain(es.demoStates.demo_reset.text);
    expect(dale()).toHaveProperty("disabled", true);
    expect(screen.getByText(es.summary.status.superseded)).toBeTruthy();
    expect(offer()).toHaveLength(1);
    fireEvent.change(field(), { target: { value: "hola" } });
    expect(sendButton()).toHaveProperty("disabled", true);
  });

  it.each(["demo_busy", "demo_paused", "rate_limited"] as const)(
    "keeps exactly one offer when the new conversation is answered %s",
    async (code) => {
      const fake = await reset();
      fireEvent.click(offerButton());
      await fake.release(failure(code, { conversation_id: null }));
      expect(screen.getByText(es.demoStates[code].title)).toBeTruthy();
      expect(offer()).toHaveLength(1);
      expect(sendButton()).toHaveProperty("disabled", true);
    },
  );

  it("keeps one offer after a spent press cap, a reset and a refused create", async () => {
    const fake = await withProposal();
    fireEvent.click(dale());
    await fake.release(failure("rate_limited", { seq: 2, pending_proposal_id: PROPOSAL_A }));
    say("otra cosa");
    await fake.release(failure("demo_reset", { conversation_id: null, pending_proposal_id: null }));
    expect(offer()).toHaveLength(1);
    fireEvent.click(offerButton());
    await fake.release(failure("demo_busy", { conversation_id: null }));
    expect(screen.getByText(es.demoStates.presses_blocked.title)).toBeTruthy();
    expect(offer()).toHaveLength(1);
  });

  it("keeps one offer while the new conversation is being opened", async () => {
    await reset();
    fireEvent.click(offerButton());
    expect(offer()).toHaveLength(1);
    expect(offerButton()).toHaveProperty("disabled", true);
  });

  it("opens the new conversation, already accepted, with the version", async () => {
    const fake = await reset();
    fireEvent.click(offerButton());
    expect(fake.api.createConversation).toHaveBeenLastCalledWith(DEMO.notice_version);
    await fake.release(envelope({ conversation_id: OTHER_CONVERSATION }));
    expect(screen.queryByText(es.demoStates.demo_reset.title)).toBeNull();
    fireEvent.change(field(), { target: { value: "hola" } });
    expect(sendButton()).toHaveProperty("disabled", false);
  });
});

describe("the reload request replaces the acceptance refusal (DD42)", () => {
  it("shows the reload request alone when the refusal came from a newer notice", async () => {
    const fake = await demoPage();
    fake.api.readContract.mockResolvedValue(contractInfo(NEWER_DEMO));
    fireEvent.click(accept());
    say();
    await fake.release(failure("notice_not_accepted", { conversation_id: null }));
    await screen.findByText(es.noticeChanged);
    expect(screen.queryByText(es.demoStates.notice_not_accepted.title)).toBeNull();
  });
});

describe("the accept step under a spent turn cap (O7)", () => {
  /** A conversation whose turn cap is spent, then a create the host refuses for the notice. */
  async function refusedUnderTurnCap() {
    const fake = await demoPage();
    fireEvent.click(accept());
    say();
    await fake.release(envelope());
    await fake.release(failure("rate_limited", { seq: 0 }));
    fireEvent.click(offerButton());
    await fake.release(failure("notice_not_accepted", { conversation_id: null }));
    return fake;
  }

  it("shows the accept step again instead of looping the refusal", async () => {
    const fake = await refusedUnderTurnCap();
    expect(accept()).toBeTruthy();
    expect(offer()).toHaveLength(0);
    fireEvent.click(accept());
    expect(fake.api.createConversation).toHaveBeenCalledTimes(2);
    fireEvent.click(offerButton());
    expect(fake.api.createConversation).toHaveBeenCalledTimes(3);
    expect(fake.api.createConversation).toHaveBeenLastCalledWith(DEMO.notice_version);
  });
});

describe("where focus goes (O7)", () => {
  it("moves to the message field once the notice is accepted", async () => {
    await demoPage();
    fireEvent.click(accept());
    expect(document.activeElement).toBe(field());
  });

  it("moves to the message field when the new-conversation button leaves", async () => {
    const fake = await demoPage();
    fireEvent.click(accept());
    say();
    await fake.release(envelope());
    await fake.release(failure("rate_limited", { seq: 0 }));
    offerButton().focus();
    fireEvent.click(offerButton());
    await fake.release(envelope({ conversation_id: OTHER_CONVERSATION }));
    expect(offer()).toHaveLength(0);
    expect(document.activeElement).toBe(field());
  });

  it("moves to the conversation heading when the composer stays disabled", async () => {
    const fake = await demoPage();
    fireEvent.click(accept());
    say();
    await fake.release(envelope());
    await fake.release(failure("rate_limited", { seq: 0 }));
    fireEvent.click(offerButton());
    await fake.release(failure("notice_not_accepted", { conversation_id: null }));
    fireEvent.click(accept());
    fireEvent.change(field(), { target: { value: "hola" } });
    expect(sendButton()).toHaveProperty("disabled", true);
    expect(document.activeElement).toBe(screen.getByRole("heading", { name: es.chat.title }));
  });
});

describe("the conversation reference (O9, S9.6)", () => {
  it("shows the conversation id once a conversation is live, in demo mode only", async () => {
    const fake = await demoPage();
    expect(screen.queryByText(es.reference.label)).toBeNull();
    fireEvent.click(accept());
    say();
    await fake.release(envelope());
    const reference = screen.getByText(CONVERSATION);
    expect(reference.closest("section")?.textContent).toContain(es.reference.label);
  });

  it("is not on a local page", async () => {
    const fake = fakeApi();
    render(<ConversationContainer api={fake.api} />);
    say();
    await fake.release(envelope());
    expect(screen.queryByText(CONVERSATION)).toBeNull();
  });
});

describe("the tool trace in demo mode (S19.3)", () => {
  it("lists the tools of a turn", async () => {
    const fake = await demoPage();
    fireEvent.click(accept());
    say();
    await fake.release(envelope());
    await fake.release(envelope({ events: [assistantText(1), toolCalled(2)], seq: 2 }));
    const panel = screen.getByRole("region", { name: es.panels.trace.title });
    expect(within(panel).getByText("search_products")).toBeTruthy();
  });
});
