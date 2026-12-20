import { safeHref } from '../markdown';
import type { Strings } from '../i18n';
import type { Citation } from '../types';

export function CitationCards({ items, onOpen, t }: { items: Citation[]; onOpen(c: Citation): void; t: Strings }) {
  const cards = items.filter((c) => safeHref(c.url));
  if (!cards.length) return null;
  return (
    <section class="cites">
      <p class="muted">{t.sources}</p>
      <ol>
        {cards.map((c) => {
          const path = Array.isArray(c.heading_path) ? c.heading_path.join(' › ') : c.heading_path;
          const meta = [path, c.effective_date].filter(Boolean).join(' · ');
          return (
            <li key={c.index}>
              <a class="card" href={safeHref(c.url)!} target="_blank" rel="noopener noreferrer" onClick={() => onOpen(c)}>
                <span class="n" aria-hidden="true">
                  {c.index}
                </span>
                <span class="body">
                  <span class="ttl">{c.title || new URL(c.url).hostname}</span>
                  {meta && <span class="meta">{meta}</span>}
                </span>
                <span class="sr-only"> {t.newTab}</span>
              </a>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
