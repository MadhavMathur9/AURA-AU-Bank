export interface SSEEvent {
  event: string;
  data: string;
}

/** Incremental text/event-stream parser; tolerant of frames split across arbitrary chunk boundaries. */
export class SSEParser {
  private buf = '';
  private cr = false;

  push(chunk: string): SSEEvent[] {
    let s = (this.cr ? '\r' : '') + chunk;
    this.cr = s.endsWith('\r');
    if (this.cr) s = s.slice(0, -1);
    this.buf += s.replace(/\r\n?/g, '\n');
    const out: SSEEvent[] = [];
    let i: number;
    while ((i = this.buf.indexOf('\n\n')) >= 0) {
      const ev = parseFrame(this.buf.slice(0, i));
      this.buf = this.buf.slice(i + 2);
      if (ev) out.push(ev);
    }
    return out;
  }

  flush(): SSEEvent[] {
    const rest = this.buf;
    this.buf = '';
    this.cr = false;
    const ev = rest.trim() ? parseFrame(rest) : null;
    return ev ? [ev] : [];
  }
}

function parseFrame(frame: string): SSEEvent | null {
  let event = 'message';
  const data: string[] = [];
  for (const line of frame.split('\n')) {
    if (!line || line[0] === ':') continue;
    const c = line.indexOf(':');
    const field = c < 0 ? line : line.slice(0, c);
    let value = c < 0 ? '' : line.slice(c + 1);
    if (value[0] === ' ') value = value.slice(1);
    if (field === 'event') event = value;
    else if (field === 'data') data.push(value);
  }
  return data.length ? { event, data: data.join('\n') } : null;
}
