import { es } from "../i18n/es";

/** The conversation's reference (O9): what a visitor quotes to ask for its transcript to be deleted. */
export function ConversationReference({ conversationId }: { conversationId: string }) {
  return (
    <section aria-label={es.reference.label} className="text-sm text-slate-800">
      <p>
        <span className="font-semibold">{es.reference.label}:</span>{" "}
        <code className="break-all select-all">{conversationId}</code>
      </p>
      <p className="text-slate-700">{es.reference.hint}</p>
    </section>
  );
}
