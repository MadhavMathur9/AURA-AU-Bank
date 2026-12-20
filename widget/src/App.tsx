import { useEffect, useRef, useState } from 'preact/hooks';
import { ApiError, emit, fetchConfig, streamQuery } from './api';
import { DisclaimerBanner } from './components/DisclaimerBanner';
import { Message, type Msg } from './components/Message';
import { StarterChips } from './components/StarterChips';
import { VoiceRecorder } from './components/VoiceRecorder';
import { uuid } from './util';
import { bcp47, strings } from './i18n';
import { safeHref } from './markdown';
import type { Citation, DrawerProps, Lang, WidgetConfig } from './types';

const LANG_OPTIONS: [Lang, string][] = [
  ['en', 'EN'],
  ['hi-Deva', 'हिंदी'],
  ['hi-Latn', 'Hinglish'],
];
const FALLBACK_SUPPORT = 'https://www.au.bank.in/';
const FOCUSABLE = 'a[href],button:not([disabled]),textarea:not([disabled]),input:not([disabled]),select,[tabindex]:not([tabindex="-1"])';
const safeHex = (v?: string) => (v && /^#(?:[0-9a-f]{3}|[0-9a-f]{6})$/i.test(v.trim()) ? v.trim() : undefined);

export function App({ host, apiBase, lang: initialLang, sessionId, open, initialQuery, requestId, onClose }: DrawerProps) {
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [input, setInput] = useState('');
  const [lang, setLang] = useState<Lang>(initialLang);
  const [fs, setFs] = useState(0);
  const [cfg, setCfg] = useState<WidgetConfig | null>(null);
  const [aiEnabled, setAiEnabled] = useState(true);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState('');
  const [voiceError, setVoiceError] = useState('');
  const msgsRef = useRef(msgs);
  msgsRef.current = msgs;
  const abortRef = useRef<AbortController | undefined>(undefined);
  const lastReq = useRef(0);
  const dialogRef = useRef<HTMLDivElement>(null);
  const logRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const t = strings(lang);
  const supportUrl = safeHref(cfg?.support_links?.[0]?.url) || FALLBACK_SUPPORT;
  const primaryColor = safeHex(cfg?.branding?.primary);
  const accentColor = safeHex(cfg?.branding?.accent);

  useEffect(() => setLang(initialLang), [initialLang]);

  useEffect(() => {
    const ac = new AbortController();
    fetchConfig(apiBase, ac.signal)
      .then((c) => {
        setCfg(c);
        setAiEnabled(c.ai_generation_enabled !== false);
      })
      .catch(() => {});
    return () => {
      ac.abort();
      abortRef.current?.abort();
    };
  }, [apiBase]);

  useEffect(() => {
    if (!host || !('style' in host) || !host.style) return;
    if (primaryColor) host.style.setProperty('--au-purple', primaryColor);
    else host.style.removeProperty('--au-purple');
    if (accentColor) host.style.setProperty('--au-orange', accentColor);
    else host.style.removeProperty('--au-orange');
  }, [host, primaryColor, accentColor]);

  const patch = (id: string, fn: (m: Msg) => Msg) => setMsgs((all) => all.map((m) => (m.id === id ? fn(m) : m)));

  const send = async (raw: string) => {
    const query = raw.trim().slice(0, 1000);
    if (!query || abortRef.current) return;
    const ac = new AbortController();
    abortRef.current = ac;
    stickToBottom.current = true;
    setVoiceError('');
    const history = msgsRef.current
      .filter((m) => m.text && !m.error)
      .slice(-6)
      .map((m) => ({ role: m.role, content: m.text.slice(0, 2000) }));
    const aid = uuid();
    setMsgs((all) => [
      ...all,
      { id: uuid(), role: 'user', text: query, citations: [], chips: [] },
      { id: aid, role: 'assistant', text: '', citations: [], chips: [], streaming: true },
    ]);
    setInput('');
    setBusy(true);
    setStatus(t.thinking);
    try {
      await streamQuery(
        apiBase,
        { session_id: sessionId, query, language_pref: lang, history },
        (name, d) => {
          if (name === 'meta') {
            patch(aid, (m) => ({ ...m, meta: d, turnId: d.turn_id }));
            if (typeof d.ai_generation_enabled === 'boolean') setAiEnabled(d.ai_generation_enabled);
          } else if (name === 'token') patch(aid, (m) => ({ ...m, text: m.text + String(d.text ?? '') }));
          else if (name === 'citation')
            patch(aid, (m) => ({
              ...m,
              citations: [...m.citations.filter((c) => c.index !== d.index), d as Citation].sort((a, b) => a.index - b.index),
            }));
          else if (name === 'chips' && Array.isArray(d.chips)) patch(aid, (m) => ({ ...m, chips: [...m.chips, d] }));
          else if (name === 'done') patch(aid, (m) => ({ ...m, done: true, turnId: d.turn_id || m.turnId }));
        },
        ac.signal,
      );
      setStatus(t.answerReady);
    } catch (e) {
      const msg = ac.signal.aborted ? t.stopped : e instanceof ApiError ? t.error : t.offline;
      patch(aid, (m) => ({ ...m, error: msg }));
      setStatus(msg);
    } finally {
      patch(aid, (m) => ({ ...m, streaming: false }));
      abortRef.current = undefined;
      setBusy(false);
    }
  };

  useEffect(() => {
    if (open) inputRef.current?.focus();
    if (open && requestId !== lastReq.current) {
      lastReq.current = requestId;
      if (initialQuery) send(initialQuery);
    }
  }, [open, requestId]);

  useEffect(() => {
    if (!open || !logRef.current || !stickToBottom.current) return;
    logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [msgs, open]);

  useEffect(() => {
    if (!open) return;
    const prevFocus = document.activeElement as HTMLElement | null;
    const hidden: [Element, string | null][] = [];
    let cur: Element | null = host;
    while (cur && cur.parentElement) {
      for (const sib of Array.from(cur.parentElement.children)) {
        if (sib === cur || sib.tagName === 'SCRIPT' || sib.tagName === 'STYLE') continue;
        hidden.push([sib, sib.getAttribute('aria-hidden')]);
        sib.setAttribute('aria-hidden', 'true');
      }
      if (cur.parentElement === document.body) break;
      cur = cur.parentElement;
    }
    const onDocKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) {
        e.preventDefault();
        onClose();
      }
    };
    const onFocusIn = (e: FocusEvent) => {
      const dlg = dialogRef.current;
      if (!dlg) return;
      const path = e.composedPath();
      if (!path.includes(dlg) && !(host && path.includes(host))) {
        const first = dlg.querySelector<HTMLElement>(FOCUSABLE);
        (first || inputRef.current || dlg).focus();
      }
    };
    document.addEventListener('keydown', onDocKeyDown);
    document.addEventListener('focusin', onFocusIn);
    return () => {
      document.removeEventListener('keydown', onDocKeyDown);
      document.removeEventListener('focusin', onFocusIn);
      for (const [sib, prev] of hidden) {
        if (prev === null) sib.removeAttribute('aria-hidden');
        else sib.setAttribute('aria-hidden', prev);
      }
      if (!host?.shadowRoot?.activeElement && prevFocus && prevFocus !== document.body && prevFocus.isConnected) {
        prevFocus.focus();
      }
    };
  }, [open, host, onClose]);

  const switchLang = (to: Lang) => {
    if (to === lang) return;
    emit(host, 'au_ai_language_switched', { from: lang, to });
    setLang(to);
  };

  const lastBot = () => [...msgsRef.current].reverse().find((m) => m.role === 'assistant');
  const escalate = (m?: Msg) => emit(host, 'au_ai_escalated', { turn_id: m?.turnId ?? null, route: m?.meta?.route ?? null });
  const cite = (m: Msg, c: Citation) => emit(host, 'au_ai_citation_clicked', { turn_id: m.turnId ?? null, index: c.index, url: c.url });

  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.stopPropagation();
      onClose();
      return;
    }
    if (e.key !== 'Tab' || !dialogRef.current) return;
    const items = Array.from(dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
      (x) => x.getClientRects().length > 0 || x === inputRef.current,
    );
    if (!items.length) return;
    const active = (dialogRef.current.getRootNode() as ShadowRoot | Document).activeElement;
    const first = items[0];
    const last = items[items.length - 1];
    if (e.shiftKey && (active === first || !dialogRef.current.contains(active))) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (active === last || !dialogRef.current.contains(active))) {
      e.preventDefault();
      first.focus();
    }
  };

  if (!open) return null;

  const drawerStyle =
    primaryColor || accentColor
      ? ({
          ...(primaryColor ? { '--au-purple': primaryColor } : {}),
          ...(accentColor ? { '--au-orange': accentColor } : {}),
        } as Record<string, string>)
      : undefined;

  return (
    <>
      <div class="backdrop" onClick={onClose} />
      <div
        ref={dialogRef}
        class={`drawer fs-${fs}`}
        style={drawerStyle}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="au-title"
        lang={bcp47(lang)}
        onKeyDown={onKeyDown}
      >
        <header class="hd">
          <span class="logo" aria-hidden="true">
            {cfg?.branding?.logo_text || 'AU'}
          </span>
          <h2 id="au-title">{cfg?.branding?.title || t.title}</h2>
          <div class="langs" role="group" aria-label={t.langLabel}>
            {LANG_OPTIONS.map(([code, label]) => (
              <button key={code} type="button" lang={bcp47(code)} aria-pressed={lang === code} onClick={() => switchLang(code)}>
                {label}
              </button>
            ))}
          </div>
          <button
            type="button"
            class="icon"
            aria-label={`${t.textSize}: ${t.sizes[fs]}`}
            onClick={() => setFs((fs + 1) % 3)}
          >
            A<span aria-hidden="true">+</span>
          </button>
          <button type="button" class="icon" aria-label={t.close} onClick={onClose}>
            <span aria-hidden="true">×</span>
          </button>
        </header>
        <DisclaimerBanner text={cfg?.disclaimer} aiEnabled={aiEnabled} t={t} />
        <div
          ref={logRef}
          class="log"
          role="log"
          aria-live="off"
          aria-busy={busy}
          aria-label={t.title}
          onScroll={(e) => {
            const el = e.currentTarget;
            stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 48;
          }}
        >
          {msgs.length === 0 && <StarterChips chips={cfg?.starter_chips || []} onQuery={send} t={t} />}
          {msgs.map((m) => (
            <Message
              key={m.id}
              m={m}
              t={t}
              apiBase={apiBase}
              supportUrl={supportUrl}
              onQuery={send}
              onCite={cite}
              onEscalate={escalate}
            />
          ))}
        </div>
        {voiceError && (
          <p class="alert err voice-err" role="alert">
            {voiceError}
          </p>
        )}
        <form
          class="composer"
          onSubmit={(e) => {
            e.preventDefault();
            send(input);
          }}
        >
          <label for="au-q" class="sr-only">
            {t.inputLabel}
          </label>
          <textarea
            id="au-q"
            ref={inputRef}
            rows={2}
            maxLength={1000}
            placeholder={t.placeholder}
            value={input}
            onInput={(e) => setInput((e.target as HTMLTextAreaElement).value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
                e.preventDefault();
                send(input);
              }
            }}
          />
          <VoiceRecorder
            apiBase={apiBase}
            t={t}
            onStatus={(msg) => {
              setVoiceError('');
              setStatus(msg);
            }}
            onError={(msg) => {
              setStatus('');
              setVoiceError(msg);
            }}
            onTranscript={(text) => {
              setVoiceError('');
              setInput(text.slice(0, 1000));
              inputRef.current?.focus();
            }}
          />
          {busy ? (
            <button type="button" class="btn" onClick={() => abortRef.current?.abort()}>
              {t.stop}
            </button>
          ) : (
            <button type="submit" class="btn primary" disabled={!input.trim()}>
              {t.send}
            </button>
          )}
        </form>
        <div class="ft">
          <p class="hint" role="status" aria-live="polite">
            {status}
          </p>
          <a class="btn escalate" href={supportUrl} target="_blank" rel="noopener noreferrer" onClick={() => escalate(lastBot())}>
            {t.human}
            <span class="sr-only"> {t.newTab}</span>
          </a>
        </div>
      </div>
    </>
  );
}
