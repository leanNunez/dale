// The page in demo mode: the notice banner, the accept step and the conversation reference
// (O7, O9). Local mode is the v0.2 page.
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { es } from "../i18n/es";
import { BLOCKED_CODES } from "../state/reducer";
import {
  CONVERSATION,
  DEMO,
  NEWER_DEMO,
  contractInfo,
  envelope,
  failure,
} from "../test/factories";
import { fakeApi } from "../test/fakeApi";
import { ConversationContainer } from "./ConversationContainer";

const field = () => screen.getByLabelText(es.composer.label) as HTMLTextAreaElement;
const sendButton = () => screen.getByRole("button", { name: es.composer.send });
const accept = () => screen.getByRole("button", { name: es.accept.button });
const privacyName = `${es.banner.link} ${es.banner.newTab}`;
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
    expect(screen.getByRole("alert").textContent).toContain("Mensaje fijo");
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
