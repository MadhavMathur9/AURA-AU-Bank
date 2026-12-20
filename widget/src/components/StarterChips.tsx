import { safeHref } from '../markdown';
import type { Strings } from '../i18n';
import type { ChipGroup } from '../types';

export function Chips({
  group,
  onQuery,
  onEscalate,
  t,
}: {
  group: ChipGroup;
  onQuery(q: string): void;
  onEscalate?(): void;
  t: Strings;
}) {
  return (
    <div class="chips" role="group" aria-label={group.kind === 'support' ? t.support : t.suggestions}>
      {group.chips.map((c) => {
        const href = safeHref(c.url);
        if (href && (group.kind === 'support' || !c.query))
          return (
            <a
              key={c.id}
              class="chip"
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              onClick={group.kind === 'support' ? () => onEscalate?.() : undefined}
            >
              {c.label}
              <span class="sr-only"> {t.newTab}</span>
            </a>
          );
        return c.query ? (
          <button key={c.id} type="button" class="chip" onClick={() => onQuery(c.query!)}>
            {c.label}
          </button>
        ) : null;
      })}
    </div>
  );
}

export function StarterChips({
  chips,
  onQuery,
  t,
}: {
  chips: { label: string; query: string }[];
  onQuery(q: string): void;
  t: Strings;
}) {
  if (!chips.length) return null;
  return (
    <div class="starters">
      <p class="muted">{t.tryAsking}</p>
      <Chips group={{ kind: 'suitability', chips: chips.map((c, i) => ({ id: String(i), ...c })) }} onQuery={onQuery} t={t} />
    </div>
  );
}
