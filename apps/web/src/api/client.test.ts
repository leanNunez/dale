import { afterEach, describe, expect, it, vi } from "vitest";

import { CONVERSATION, DEMO, PROPOSAL_A, contractInfo, envelope, failure } from "../test/factories";
import { sampleNotice } from "../test/samples";
import { ClientError, createApi } from "./client";

type FetchCall = [input: string, init: RequestInit];

function respond(body: string, status = 200) {
  return vi.fn<(input: string, init: RequestInit) => Promise<Response>>(() =>
    Promise.resolve(new Response(body, { status })),
  );
}
const asFetch = (fn: ReturnType<typeof respond>) => fn as unknown as typeof fetch;
const calls = (fn: ReturnType<typeof respond>) => fn.mock.calls as FetchCall[];

afterEach(() => {
  vi.restoreAllMocks();
});

describe("requests", () => {
  it("creates a conversation with a same-origin relative POST of an empty JSON object", async () => {
    const fetchFn = respond(JSON.stringify(envelope()), 201);
    const reply = await createApi(asFetch(fetchFn)).createConversation();

    const [[url, init]] = calls(fetchFn) as [FetchCall];
    expect(url).toBe("/v1/conversations");
    expect(init.method).toBe("POST");
    expect(init.headers).toEqual({ "Content-Type": "application/json" });
    expect(init.body).toBe("{}");
    expect(reply).toEqual(envelope());
  });

  it("creates with the notice version the customer accepted, and with nothing else", async () => {
    const fetchFn = respond(JSON.stringify(envelope()), 201);
    await createApi(asFetch(fetchFn)).createConversation(7);

    const [[url, init]] = calls(fetchFn) as [FetchCall];
    expect(url).toBe("/v1/conversations");
    expect(init.method).toBe("POST");
    expect(init.body).toBe('{"notice_version":7}');
  });

  it("posts each command to its own route with exactly the fields the contract names", async () => {
    const fetchFn = respond(JSON.stringify(envelope()));
    const api = createApi(asFetch(fetchFn));
    await api.sendMessage(CONVERSATION, "Quiero 2 bolsas de harina");
    await api.press(CONVERSATION, PROPOSAL_A);
    await api.cancel(CONVERSATION, PROPOSAL_A);

    const seen = calls(fetchFn).map(([url, init]) => [url, init.method, init.body]);
    const base = `/v1/conversations/${CONVERSATION}`;
    expect(seen).toEqual([
      [`${base}/messages`, "POST", JSON.stringify({ text: "Quiero 2 bolsas de harina" })],
      [`${base}/confirm`, "POST", JSON.stringify({ proposal_id: PROPOSAL_A })],
      [`${base}/cancel`, "POST", JSON.stringify({ proposal_id: PROPOSAL_A })],
    ]);
    for (const [url] of calls(fetchFn)) {
      expect(url.startsWith("/")).toBe(true); // same origin: no scheme, no host
    }
  });

  it("encodes the conversation id so it cannot change the path", async () => {
    const fetchFn = respond(JSON.stringify(envelope()));
    await createApi(asFetch(fetchFn)).sendMessage("a/../b?x=1", "hola");
    expect(calls(fetchFn)[0]?.[0]).toBe("/v1/conversations/a%2F..%2Fb%3Fx%3D1/messages");
  });

  it("sets no timeout and no abort signal: the server bounds a turn (D17, ADR 0011)", async () => {
    const timer = vi.spyOn(globalThis, "setTimeout");
    const abortTimeout = vi.spyOn(AbortSignal, "timeout");
    const fetchFn = respond(JSON.stringify(envelope()));
    await createApi(asFetch(fetchFn)).sendMessage(CONVERSATION, "hola");

    const init = calls(fetchFn)[0]?.[1] ?? {};
    expect(Object.keys(init).sort()).toEqual(["body", "headers", "method"]);
    expect(timer).not.toHaveBeenCalled();
    expect(abortTimeout).not.toHaveBeenCalled();
  });
});

describe("responses", () => {
  it.each([200, 201])("parses a %i body into the envelope", async (status) => {
    const body = envelope({ pending_proposal_id: PROPOSAL_A, seq: 4 });
    const reply = await createApi(
      asFetch(respond(JSON.stringify(body), status)),
    ).sendMessage(CONVERSATION, "hola");
    expect(reply).toEqual(body);
  });

  it.each([404, 409, 422, 500, 503])(
    "parses a %i error envelope instead of throwing, so the page can show its code",
    async (status) => {
      const body = failure("conversation_busy");
      const reply = await createApi(
        asFetch(respond(JSON.stringify(body), status)),
      ).sendMessage(CONVERSATION, "hola");
      expect(reply.error?.code).toBe("conversation_busy");
      expect(reply).toEqual(body);
    },
  );

  it("keeps an event type it was not built for, so the reducer can ignore it", async () => {
    const body = { ...envelope(), events: [{ v: 1, seq: 1, type: "SomethingNew", data: {} }] };
    const reply = await createApi(asFetch(respond(JSON.stringify(body)))).createConversation();
    expect(reply.events).toHaveLength(1);
  });
});

describe("failures that are not an envelope", () => {
  const html = "<html><body><h1>502 Bad Gateway</h1><script>alert(1)</script></body></html>";

  it("rejects an HTML error page as malformed and never carries its text", async () => {
    const error = await createApi(asFetch(respond(html, 502)))
      .createConversation()
      .catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ClientError);
    expect(error).toMatchObject({ kind: "malformed_response", status: 502 });
    expect(String((error as ClientError).message)).not.toContain("<");
    expect(String((error as ClientError).message)).not.toContain("Bad Gateway");
  });

  it.each([
    ["an empty body", ""],
    ["JSON that is not an envelope", '{"detail":"Not Found"}'],
    ["a JSON array", "[]"],
    ["JSON null", "null"],
    ["an envelope of another version", JSON.stringify({ ...envelope(), v: 2 })],
    ["events that are not a list", JSON.stringify({ ...envelope(), events: {} })],
    ["a numeric pending id", JSON.stringify({ ...envelope(), pending_proposal_id: 7 })],
  ])("rejects %s as malformed", async (_name, body) => {
    const error = await createApi(asFetch(respond(body, 200)))
      .createConversation()
      .catch((e: unknown) => e);
    expect(error).toMatchObject({ kind: "malformed_response", status: 200 });
  });

  it("reports a body cut off while it is read as a network failure, not a malformed one", async () => {
    const reset = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('{"v":1,'));
        controller.error(new TypeError("terminated: other side closed"));
      },
    });
    const fetchFn = vi.fn(() => Promise.resolve(new Response(reset, { status: 200 })));
    const error = await createApi(fetchFn as unknown as typeof fetch)
      .createConversation()
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ClientError);
    expect(error).toMatchObject({ kind: "network", status: 200 });
  });

  it("reports a body that was read whole but is not JSON as malformed", async () => {
    const error = await createApi(asFetch(respond('{"v":1,', 200)))
      .createConversation()
      .catch((e: unknown) => e);
    expect(error).toMatchObject({ kind: "malformed_response", status: 200 });
  });

  it("reports a refused connection as a network failure with no status", async () => {
    const fetchFn = vi.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    const error = await createApi(fetchFn as unknown as typeof fetch)
      .createConversation()
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ClientError);
    expect(error).toMatchObject({ kind: "network", status: null });
  });
});

describe("reading the contract (DD42, W5)", () => {
  it("reads GET /v1/contract from the same origin with no body, no timeout and no signal", async () => {
    const fetchFn = respond(JSON.stringify(contractInfo()));
    const reply = await createApi(asFetch(fetchFn)).readContract();

    const [[url, init]] = calls(fetchFn) as [FetchCall];
    expect(url).toBe("/v1/contract");
    expect(init.method).toBe("GET");
    expect(init.body).toBeUndefined();
    expect(Object.keys(init).sort()).toEqual(["method"]);
    expect(reply).toEqual(contractInfo());
  });

  it("reads demo: null in local mode and the notice and retention in demo mode", async () => {
    const local = await createApi(asFetch(respond(JSON.stringify(contractInfo())))).readContract();
    expect(local.demo).toBeNull();
    const demo = await createApi(
      asFetch(respond(JSON.stringify(contractInfo(DEMO)))),
    ).readContract();
    expect(demo.demo).toEqual({ notice_version: 1, retention_days: 30 });
  });

  it("takes the notice of the contract's own notice.json as a demo field (S5.3)", async () => {
    const reply = await createApi(
      asFetch(respond(JSON.stringify(contractInfo(sampleNotice() as typeof DEMO)))),
    ).readContract();
    expect(reply.demo).toEqual(sampleNotice());
  });

  it("keeps an additive field and a command or event it was not built for", async () => {
    const body = { ...contractInfo(DEMO), later: true, commands: ["SomethingNew"] };
    const reply = await createApi(asFetch(respond(JSON.stringify(body)))).readContract();
    expect(reply.commands).toEqual(["SomethingNew"]);
  });

  it.each([
    ["an empty body", ""],
    ["an HTML page", "<html><body>502</body></html>"],
    ["JSON that is not a contract", '{"detail":"Not Found"}'],
    ["a JSON array", "[]"],
    ["a contract of another version", JSON.stringify({ ...contractInfo(), v: 2 })],
    ["events that are not a list", JSON.stringify({ ...contractInfo(), events: {} })],
    ["a missing demo field", JSON.stringify({ v: 1, events: [], commands: [] })],
    ["a demo field that is not an object", JSON.stringify({ ...contractInfo(), demo: true })],
    [
      "a notice version that is not a whole number",
      JSON.stringify(contractInfo({ notice_version: 1.5, retention_days: 30 })),
    ],
    [
      "a retention that is text",
      JSON.stringify({ ...contractInfo(), demo: { notice_version: 1, retention_days: "30" } }),
    ],
    [
      "a demo field with no retention",
      JSON.stringify({ ...contractInfo(), demo: { notice_version: 1 } }),
    ],
  ])("rejects %s as malformed, never carrying its text", async (_name, body) => {
    const error = await createApi(asFetch(respond(body, 200)))
      .readContract()
      .catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ClientError);
    expect(error).toMatchObject({ kind: "malformed_response", status: 200 });
  });

  it("reports a refused connection as a network failure with no status", async () => {
    const fetchFn = vi.fn(() => Promise.reject(new TypeError("Failed to fetch")));
    const error = await createApi(fetchFn as unknown as typeof fetch)
      .readContract()
      .catch((e: unknown) => e);
    expect(error).toMatchObject({ kind: "network", status: null });
  });
});
