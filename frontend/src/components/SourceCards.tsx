"use client";

export interface RagSource {
  title: string;
  url: string;
}

/**
 * Extracts the trailing "## Sources" section of an assistant answer and the
 * markdown links inside it, so sources can be rendered as a card grid
 * instead of a plain list inside the answer body.
 */
export function extractSources(content: string): {
  body: string;
  sources: RagSource[];
} {
  const match = content.match(/(^|\n)##\s*Sources\s*(:)?\s*\n?/i);
  if (!match || match.index === undefined) return { body: content, sources: [] };

  const body = content.slice(0, match.index).trimEnd();
  const sourcesSection = content.slice(match.index + match[0].length);
  const linkPattern = /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g;
  const sources: RagSource[] = [];
  let link: RegExpExecArray | null;
  while ((link = linkPattern.exec(sourcesSection)) !== null) {
    sources.push({ title: link[1], url: link[2] });
  }
  return { body, sources };
}

export default function SourceCards({ sources }: { sources: RagSource[] }) {
  if (sources.length === 0) return null;

  return (
    <div className="mt-4">
      <span className="text-[11px] font-semibold uppercase tracking-wide text-ink-passive">
        Sources
      </span>
      <div className="mt-2 grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-3">
        {sources.map((source) => (
          <a
            key={source.url}
            href={source.url}
            target="_blank"
            rel="noopener noreferrer"
            className="block rounded-md border border-subtle border-l-2 border-l-ai bg-elevated p-3 transition-colors hover:border-accent/60"
          >
            <p className="break-words text-xs font-medium leading-snug text-ink-primary">
              {source.title}
            </p>
            <p className="mt-1 truncate text-[11px] text-ai">{source.url}</p>
          </a>
        ))}
      </div>
    </div>
  );
}
