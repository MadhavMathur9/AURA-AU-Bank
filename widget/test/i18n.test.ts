import { describe, expect, it } from 'vitest';
import { bcp47, strings, type Strings } from '../src/i18n';

describe('i18n', () => {
  it('defines complete Hindi and Hinglish translations with no fallback gaps', () => {
    const en = strings('en');
    const hi = strings('hi-Deva');
    const hl = strings('hi-Latn');

    expect(strings('auto')).toEqual(en);
    expect(Object.keys(hi).sort()).toEqual(Object.keys(en).sort());
    expect(Object.keys(hl).sort()).toEqual(Object.keys(en).sort());

    const allowedSame = new Set<keyof Strings>(['title']);
    for (const key of Object.keys(en) as (keyof Strings)[]) {
      if (Array.isArray(en[key])) {
        expect(hi[key]).toHaveLength(en[key].length);
        expect(hl[key]).toHaveLength(en[key].length);
        expect(hi[key]).not.toEqual(en[key]);
        expect(hl[key]).not.toEqual(en[key]);
      } else {
        expect(String(hi[key]).trim().length).toBeGreaterThan(0);
        expect(String(hl[key]).trim().length).toBeGreaterThan(0);
        if (!allowedSame.has(key)) {
          expect(hi[key], `hi.${key}`).not.toBe(en[key]);
          expect(hl[key], `hl.${key}`).not.toBe(en[key]);
        }
      }
    }
  });

  it('maps language preferences to BCP-47 tags', () => {
    expect(bcp47('en')).toBe('en');
    expect(bcp47('hi-Deva')).toBe('hi');
    expect(bcp47('hi-Latn')).toBe('hi-Latn');
    expect(bcp47('auto')).toBeUndefined();
    expect(bcp47(undefined)).toBeUndefined();
  });
});
