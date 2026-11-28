// The only module that talks to the host (D21, W10). Same-origin relative URLs, JSON in and out,
// no timeout and no abort signal: the server bounds a turn (its deadline, plus one round of tool
// statements under the statement timeout, plus the 30 s verifier; ADR 0011) and a sync turn
// cannot be cancelled, so the page shows a pending state instead (D17, B6). Any HTTP status is parsed into a ResponseEnvelope, because an error is an
// envelope with `error` set; only a body that is not an envelope is a failure, and its text is
// never kept, so a proxy's HTML page can never reach the document.
import type { ContractInfo, ResponseEnvelope } from "../contract";

export type ClientFailure = "network" | "malformed_response";

export class ClientError extends Error {
  readonly kind: ClientFailure;
  /** The HTTP status, or null when no response arrived (a body cut short keeps its status). */
  readonly status: number | null;

  constructor(kind: ClientFailure, status: number | null) {
    super(kind === "network" ? "The host could not be reached" : "The host sent an unexpected body");
    this.name = "ClientError";
    this.kind = kind;
    this.status = status;
  }
}

export interface Api {
  /** `GET /v1/contract` (read-only): what the host is, and in demo mode its notice. */
  readContract(): Promise<ContractInfo>;
  /**
   * Opens a conversation. A demo host needs the notice version the customer accepted; without
   * one the body is empty, which a local host ignores and a demo host refuses (S7.2).
   */
  createConversation(noticeVersion?: number): Promise<ResponseEnvelope>;
  sendMessage(conversationId: string, text: string): Promise<ResponseEnvelope>;
  press(conversationId: string, proposalId: string): Promise<ResponseEnvelope>;
  cancel(conversationId: string, proposalId: string): Promise<ResponseEnvelope>;
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const isStringOrNull = (value: unknown) => value === null || typeof value === "string";

/**
 * The shape the page relies on, not the whole closed schema: contract v1 is additive, so an
 * unknown event type or field must pass through (the reducer ignores what it does not know).
 */
export function isEnvelope(value: unknown): value is ResponseEnvelope {
  return (
    isObject(value) &&
    value["v"] === 1 &&
    typeof value["seq"] === "number" &&
    Array.isArray(value["events"]) &&
    isStringOrNull(value["conversation_id"]) &&
    isStringOrNull(value["pending_proposal_id"]) &&
    (value["error"] === null || isObject(value["error"]))
  );
}

interface Exchange {
  status: number;
  body: unknown;
}

const isCount = (value: unknown) => typeof value === "number" && Number.isSafeInteger(value);

/**
 * The part of the contract body the page reads: the version and `demo`, which is null in local
 * mode or the two whole numbers of the notice. The lists of events and commands only have to be
 * lists (v1 is additive: an entry or a field the page does not know passes through).
 */
export function isContractInfo(value: unknown): value is ContractInfo {
  if (
    !isObject(value) ||
    value["v"] !== 1 ||
    !Array.isArray(value["events"]) ||
    !Array.isArray(value["commands"])
  ) {
    return false;
  }
  const demo = value["demo"];
  return (
    demo === null ||
    (isObject(demo) && isCount(demo["notice_version"]) && isCount(demo["retention_days"]))
  );
}

export function createApi(
  fetchFn: typeof fetch = (input, init) => globalThis.fetch(input, init),
): Api {
  /** One request, whatever its method: the body as parsed JSON, or a ClientError. */
  async function exchange(path: string, init: RequestInit): Promise<Exchange> {
    let response: Response;
    try {
      response = await fetchFn(path, init);
    } catch {
      throw new ClientError("network", null);
    }
    let text: string;
    try {
      text = await response.text();
    } catch {
      throw new ClientError("network", response.status); // the connection broke mid-body
    }
    try {
      return { status: response.status, body: JSON.parse(text) };
    } catch {
      throw new ClientError("malformed_response", response.status);
    }
  }

  async function post(path: string, body: unknown): Promise<ResponseEnvelope> {
    const { status, body: parsed } = await exchange(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!isEnvelope(parsed)) {
      throw new ClientError("malformed_response", status);
    }
    return parsed;
  }

  const route = (id: string, action: string) =>
    `/v1/conversations/${encodeURIComponent(id)}/${action}`;

  return {
    readContract: async () => {
      const { status, body } = await exchange("/v1/contract", { method: "GET" });
      if (!isContractInfo(body)) throw new ClientError("malformed_response", status);
      return body;
    },
    createConversation: (noticeVersion) =>
      post("/v1/conversations", noticeVersion === undefined ? {} : { notice_version: noticeVersion }),
    sendMessage: (id, text) => post(route(id, "messages"), { text }),
    press: (id, proposalId) => post(route(id, "confirm"), { proposal_id: proposalId }),
    cancel: (id, proposalId) => post(route(id, "cancel"), { proposal_id: proposalId }),
  };
}
