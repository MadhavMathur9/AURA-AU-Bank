import { render } from 'preact';
import { describe, expect, it } from 'vitest';
import { renderMarkdown } from '../src/markdown';

function md(src: string) {
  const el = document.createElement('div');
  render(<>{renderMarkdown(src)}</>, el);
  return el;
}

describe('markdown renderer', () => {
  it('renders GFM pipe tables as real tables with scoped headers', () => {
    const el = md('Fees:\n\n| Card | Annual fee |\n|---|---:|\n| LIT | ₹0 |\n| Zenith | **₹7,999** |');
    const table = el.querySelector('table')!;
    expect(table).toBeTruthy();
    expect([...table.querySelectorAll('thead th')].map((th) => [th.textContent, th.getAttribute('scope')])).toEqual([
      ['Card', 'col'],
      ['Annual fee', 'col'],
    ]);
    const rows = table.querySelectorAll('tbody tr');
    expect(rows).toHaveLength(2);
    expect(rows[0].querySelector('th')!.getAttribute('scope')).toBe('row');
    expect(rows[1].querySelector('td strong')!.textContent).toBe('₹7,999');
    expect(rows[1].querySelector('td')!.className).toBe('al-r');
  });

  it('renders paragraphs, bold, lists, citations and https links', () => {
    const el = md('Hello **world** [1]\n\n- one\n- two\n\n1. a\n2. b\n\nSee [site](https://www.au.bank.in/x).');
    expect(el.querySelector('p strong')!.textContent).toBe('world');
    expect(el.querySelector('sup.cite')!.textContent).toBe('[1]');
    expect(el.querySelectorAll('ul li')).toHaveLength(2);
    expect(el.querySelectorAll('ol li')).toHaveLength(2);
    const a = el.querySelector('a')!;
    expect(a.getAttribute('href')).toBe('https://www.au.bank.in/x');
    expect(a.getAttribute('target')).toBe('_blank');
    expect(a.getAttribute('rel')).toContain('noopener');
  });

  it('never renders raw HTML or unsafe links', () => {
    const el = md(
      '<script>alert(1)</script> <img src=x onerror=alert(1)>\n\n[x](javascript:alert(1)) [y](http://insecure.example) [z](data:text/html,hi)\n\n| <b>h</b> |\n|---|\n| <iframe src="https://evil"> |',
    );
    expect(el.querySelector('script, img, iframe, b')).toBeNull();
    expect(el.querySelectorAll('a')).toHaveLength(0);
    expect(el.textContent).toContain('<script>alert(1)</script>');
    expect(el.innerHTML).not.toMatch(/javascript:|onerror=alert[^)]*>|<script/i);
  });
});
