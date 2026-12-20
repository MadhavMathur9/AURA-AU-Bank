import { h, type ComponentChildren, type VNode } from 'preact';

/**
 * Tiny Markdown â†’ VNode renderer for streamed answers. Never produces HTML strings:
 * all text becomes escaped text nodes, and only https: links become anchors.
 * Supports paragraphs, headings (as bold lines), **bold**, `code`, [text](https://...),
 * citation markers [n], -/* /1. lists and GFM pipe tables.
 */

export function safeHref(url: string | undefined | null): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    if (u.protocol === 'https:') return u.href;
    // Local demo corpus only (http://127.0.0.1 / localhost); never other plain-http hosts.
    return u.protocol === 'http:' && (u.hostname === '127.0.0.1' || u.hostname === 'localhost') ? u.href : null;
  } catch {
    return null;
  }
}

const INLINE = /\*\*([^*\n]+?)\*\*|\[([^\]\n]+)\]\(([^)\s]+)\)|\[(\d{1,3})\]|`([^`\n]+)`/g;

export function inline(text: string): ComponentChildren[] {
  const out: ComponentChildren[] = [];
  let last = 0;
  for (const m of text.matchAll(new RegExp(INLINE.source, 'g'))) {
    const i = m.index!;
    if (i > last) out.push(text.slice(last, i));
    if (m[1] != null) out.push(h('strong', null, inline(m[1])));
    else if (m[2] != null) {
      const href = safeHref(m[3]);
      out.push(href ? h('a', { href, target: '_blank', rel: 'noopener noreferrer' }, m[2]) : m[2]);
    } else if (m[4] != null) out.push(h('sup', { class: 'cite' }, `[${m[4]}]`));
    else out.push(h('code', null, m[5]));
    last = i + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

const SEP = /^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$/;
const LIST = /^(?:([-*+])|(\d{1,3})[.)])\s+(.*)$/;
const HEAD = /^#{1,6}\s+(.*)$/;

function cells(row: string): string[] {
  let r = row.trim();
  if (r.startsWith('|')) r = r.slice(1);
  if (r.endsWith('|') && !r.endsWith('\\|')) r = r.slice(0, -1);
  return r.split(/(?<!\\)\|/).map((c) => c.trim().replace(/\\\|/g, '|'));
}

function table(header: string, sep: string, rows: string[]): VNode {
  const head = cells(header);
  const align = cells(sep).map((s) => (s.endsWith(':') ? (s.startsWith(':') ? 'al-c' : 'al-r') : undefined));
  const body = rows.map(cells);
  return h(
    'div',
    { class: 'tbl', role: 'region', 'aria-label': head.join(', ').slice(0, 80) || 'Table', tabIndex: 0 },
    h(
      'table',
      null,
      h('thead', null, h('tr', null, head.map((c, i) => h('th', { scope: 'col', class: align[i] }, inline(c))))),
      h(
        'tbody',
        null,
        body.map((r) =>
          h(
            'tr',
            null,
            head.map((_, i) =>
              i === 0
                ? h('th', { scope: 'row', class: align[i] }, inline(r[i] ?? ''))
                : h('td', { class: align[i] }, inline(r[i] ?? '')),
            ),
          ),
        ),
      ),
    ),
  );
}

export function renderMarkdown(src: string): VNode<any>[] {
  const lines = src.replace(/\r\n?/g, '\n').split('\n');
  const out: VNode<any>[] = [];
  let para: string[] = [];
  const flush = () => {
    if (para.length) out.push(h('p', null, inline(para.join(' '))));
    para = [];
  };
  let i = 0;
  while (i < lines.length) {
    const t = lines[i].trim();
    if (!t) {
      flush();
      i++;
      continue;
    }
    if (t.includes('|') && i + 1 < lines.length && SEP.test(lines[i + 1].trim()) && lines[i + 1].includes('-')) {
      flush();
      const header = t;
      const sep = lines[i + 1].trim();
      const rows: string[] = [];
      i += 2;
      while (i < lines.length && lines[i].trim().includes('|')) rows.push(lines[i++].trim());
      out.push(table(header, sep, rows));
      continue;
    }
    const hm = HEAD.exec(t);
    if (hm) {
      flush();
      out.push(h('p', { class: 'md-h' }, h('strong', null, inline(hm[1]))));
      i++;
      continue;
    }
    const lm = LIST.exec(t);
    if (lm) {
      flush();
      const ordered = !lm[1];
      const items: ComponentChildren[] = [];
      let m: RegExpExecArray | null;
      while (i < lines.length && (m = LIST.exec(lines[i].trim())) && !m[1] === ordered) {
        items.push(h('li', null, inline(m[3])));
        i++;
      }
      out.push(h(ordered ? 'ol' : 'ul', null, items));
      continue;
    }
    para.push(t);
    i++;
  }
  flush();
  return out;
}
