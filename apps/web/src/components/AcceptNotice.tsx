import { es } from "../i18n/es";

interface Props {
  /** A request is running: the step comes back with its answer. */
  disabled: boolean;
  onAccept: () => void;
}

/** The accept step: nothing opens a demo conversation until the customer has pressed this. */
export function AcceptNotice({ disabled, onAccept }: Props) {
  return (
    <section
      aria-labelledby="accept-title"
      className="rounded-lg border-2 border-slate-900 bg-white p-3"
    >
      <h3 id="accept-title" className="font-semibold">
        {es.accept.title}
      </h3>
      <p className="text-sm">{es.accept.text}</p>
      <button
        type="button"
        disabled={disabled}
        onClick={onAccept}
        className="mt-2 rounded-lg border-2 border-slate-900 bg-slate-900 px-4 py-2 font-semibold text-white hover:bg-slate-800 focus-visible:outline-4 focus-visible:outline-offset-2 focus-visible:outline-slate-900 disabled:cursor-not-allowed disabled:border-dashed disabled:border-slate-500 disabled:bg-slate-200 disabled:text-slate-700"
      >
        {es.accept.button}
      </button>
    </section>
  );
}
