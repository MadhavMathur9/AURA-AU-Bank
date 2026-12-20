import { describe, expect, it } from 'vitest';
import { SSEParser } from '../src/sse';

describe('SSEParser', () => {
  const stream =
    'event: meta\ndata: {"turn_id":"t1","route":"SINGLE_INFO"}\n\n' +
    ': keep-alive comment\n\n' +
    'event: token\r\ndata: {"text":"Hello "}\r\n\r\n' +
    'event: token\ndata: {"text":"वर्ल्ड"}\n\n' +
    'event: done\ndata: {"turn_id":"t1"}\n\n';

  it('parses frames regardless of chunk boundaries', () => {
    const whole = new SSEParser().push(stream);
    expect(whole.map((e) => e.event)).toEqual(['meta', 'token', 'token', 'done']);
    for (const size of [1, 2, 3, 7, 13]) {
      const p = new SSEParser();
      const got = [];
      for (let i = 0; i < stream.length; i += size) got.push(...p.push(stream.slice(i, i + size)));
      got.push(...p.flush());
      expect(got).toEqual(whole);
    }
    expect(JSON.parse(whole[2].data).text).toBe('वर्ल्ड');
  });

  it('joins multi-line data and flushes an unterminated final frame', () => {
    const p = new SSEParser();
    expect(p.push('event: token\ndata: a\ndata: b\n\nevent: done\ndata: {}')).toEqual([{ event: 'token', data: 'a\nb' }]);
    expect(p.flush()).toEqual([{ event: 'done', data: '{}' }]);
  });
});
