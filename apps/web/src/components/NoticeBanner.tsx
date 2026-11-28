import { es } from "../i18n/es";

/**
 * The demo's notice, always on the page in demo mode (O7): what this is, that the data is
 * fictitious, how long a conversation is kept, and a real link to the privacy page. The link opens
 * another tab, so reading it never ends the conversation held in this one.
 */
export function NoticeBanner({ retentionDays }: { retentionDays: number }) {
  return (
    <aside
      aria-label={es.banner.label}
      className="mb-4 rounded-lg border-2 border-sky-900 bg-sky-50 p-3 text-sm text-sky-950"
    >
      <p>{es.banner.text(retentionDays)}</p>
      <p className="mt-1">
        <a
          href="/privacidad"
          target="_blank"
          rel="noopener noreferrer"
          className="font-semibold underline focus-visible:outline-4 focus-visible:outline-offset-2 focus-visible:outline-sky-950"
        >
          {es.banner.link} <span className="font-normal">{es.banner.newTab}</span>
        </a>
      </p>
    </aside>
  );
}
