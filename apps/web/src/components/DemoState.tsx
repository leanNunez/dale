import { es } from "../i18n/es";
import type { DemoViewKind } from "../state/pageStates";

interface Props {
  kind: DemoViewKind;
  /** What the customer can do from this state (a new conversation, for the states that end one). */
  children?: React.ReactNode;
}

/**
 * One state of the demo (W19) in its own static Spanish words, never the host's text: the host's
 * message is not shown for these codes, so nothing server-supplied reaches the page here. The
 * mark and the title carry the meaning, not the color. A spent cap lasts the conversation, so it
 * is a `status`; a refusal that passes is announced at once, as an `alert`.
 */
export function DemoState({ kind, children }: Props) {
  const words = es.demoStates[kind];
  const persistent = kind === "presses_blocked" || kind === "turns_blocked";
  return (
    <div
      role={persistent ? "status" : "alert"}
      className="rounded-lg border-2 border-amber-800 bg-amber-50 p-3 text-sm text-amber-950"
    >
      <p className="font-semibold">
        <span aria-hidden="true">⚠ </span>
        {words.title}
      </p>
      <p>{words.text}</p>
      {children}
    </div>
  );
}
