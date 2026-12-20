import { useState } from 'preact/hooks';
import { sendFeedback } from '../api';
import { bcp47, type Strings } from '../i18n';
import { renderMarkdown } from '../markdown';
import type { ChipGroup, Citation, Meta } from '../types';
import { CitationCards } from './CitationCards';
import { Chips } from './StarterChips';

export interface Msg {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  meta?: Meta;
  turnId?: string;
  citations: Citation[];
  chips: ChipGroup[];
  streaming?: boolean;
  done?: boolean;
  error?: string;
}

interface Props {
  m: Msg;
  t: Strings;
  apiBase: string;
  supportUrl: string;
  onQuery(q: string): void;
  onCite(m: Msg, c: Citation): void;
  onEscalate(m: Msg): void;
}

function Feedback({ apiBase, turnId, t }: { apiBase: string; turnId: string; t: Strings }) {
  const [val, setVal] = useState<boolean | null>(null);
  const send = async (helpful: boolean) => {
    setVal(helpful);
    try {
      await sendFeedback(apiBase, turnId, helpful);
    } catch {
      setVal(null);
    }
  };
  return (
    <div class="fb" role="group" aria-label={`${t.helpful}?`}>
      <button type="button" class="icon" aria-pressed={val === true} aria-label={t.helpful} disabled={val !== null} onClick={() => send(true)}>
        <span aria-hidden="true">👍</span>
      </button>
      <button type="button" class="icon" aria-pressed={val === false} aria-label={t.notHelpful} disabled={val !== null} onClick={() => send(false)}>
        <span aria-hidden="true">👎</span>
      </button>
      {val !== null && (
        <span class="muted" role="status" aria-live="polite">
          {t.thanks}
        </span>
      )}
    </div>
  );
}

export function Message({ m, t, apiBase, supportUrl, onQuery, onCite, onEscalate }: Props) {
  if (m.role === 'user')
    return (
      <div class="msg user">
        <span class="sr-only">{t.you} </span>
        {m.text}
      </div>
    );
  const pii = m.meta?.pii_warning;
  return (
    <div class="msg bot" lang={bcp47(m.meta?.detected_language)}>
      <span class="sr-only">{t.bot} </span>
      {pii && (
        <p class="alert" role="alert">
          {pii}
        </p>
      )}
      {m.text ? <div class="md">{renderMarkdown(m.text)}</div> : m.streaming && <p class="muted">{t.thinking}</p>}
      {m.error && (
        <p class="alert err" role="alert">
          {m.error}
        </p>
      )}
      <CitationCards items={m.citations} onOpen={(c) => onCite(m, c)} t={t} />
      {m.chips.map((g, i) => (
        <Chips key={i} group={g} onQuery={onQuery} onEscalate={() => onEscalate(m)} t={t} />
      ))}
      {m.meta?.route === 'SECURE_ESCALATION' && (
        <a class="btn primary" href={supportUrl} target="_blank" rel="noopener noreferrer" onClick={() => onEscalate(m)}>
          {t.human}
          <span class="sr-only"> {t.newTab}</span>
        </a>
      )}
      {m.done && m.turnId && <Feedback apiBase={apiBase} turnId={m.turnId} t={t} />}
    </div>
  );
}
