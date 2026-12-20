import { bcp47, strings } from './i18n';
import css from './styles.css?inline';
import type { DrawerModule, DrawerProps, Lang } from './types';
import { uuid } from './util';

const LANGS: Lang[] = ['auto', 'en', 'hi-Deva', 'hi-Latn'];
let sheet: CSSStyleSheet | undefined;

function applyStyles(root: ShadowRoot) {
  // Constructable stylesheets are not subject to CSP style-src; <style> is the legacy fallback.
  if ('adoptedStyleSheets' in Document.prototype && 'replaceSync' in CSSStyleSheet.prototype) {
    if (!sheet) {
      sheet = new CSSStyleSheet();
      sheet.replaceSync(css);
    }
    root.adoptedStyleSheets = [sheet];
  } else {
    const s = document.createElement('style');
    s.textContent = css;
    root.append(s);
  }
}

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  attrs: Record<string, string> = {},
  ...kids: (Node | string)[]
): HTMLElementTagNameMap[K] {
  const e = document.createElement(tag);
  for (const k in attrs) e.setAttribute(k, attrs[k]);
  e.append(...kids);
  return e;
}

export function defineAssistant(load: () => Promise<DrawerModule>, tag = 'au-ai-assistant') {
  if (customElements.get(tag)) return customElements.get(tag)!;

  class AuAiAssistant extends HTMLElement {
    static observedAttributes = ['api-base', 'mode', 'lang'];
    private root?: ShadowRoot;
    private drawerP?: Promise<DrawerModule>;
    private drawer?: DrawerModule;
    private container!: HTMLDivElement;
    private trigger!: HTMLElement;
    private input?: HTMLInputElement;
    private status!: HTMLElement;
    private isOpen = false;
    private reqId = 0;
    private initial = '';
    private readonly sessionId = uuid();

    get apiBase() {
      return (this.getAttribute('api-base') || '').replace(/\/+$/, '');
    }
    get langPref(): Lang {
      const l = this.getAttribute('lang') as Lang;
      return LANGS.includes(l) ? l : 'auto';
    }
    get mode() {
      return this.getAttribute('mode') === 'launcher' ? 'launcher' : 'bar';
    }

    connectedCallback() {
      if (!this.root) {
        this.root = this.shadowRoot || this.attachShadow({ mode: 'open' });
        applyStyles(this.root);
        this.build();
      }
      this.renderDrawer();
    }

    disconnectedCallback() {
      if (this.drawer && this.container) this.drawer.unmount(this.container);
    }

    attributeChangedCallback(name: string, old: string | null, val: string | null) {
      if (!this.root || old === val) return;
      if (name === 'mode' || name === 'lang') this.build();
      this.renderDrawer();
    }

    private build() {
      const root = this.root!;
      const prevVal = this.input?.value || '';
      root.querySelector('.au-trigger')?.remove();
      this.status ||= el('p', { class: 'sr-only', role: 'status', 'aria-live': 'polite' });
      this.container ||= el('div', { class: 'drawer-host' });
      const preload = () => void this.preload().catch(() => {});
      const t = strings(this.langPref);
      const bcp = bcp47(this.langPref);
      let trigger: HTMLElement;
      let node: HTMLElement;
      if (this.mode === 'launcher') {
        trigger = el(
          'button',
          { type: 'button', class: 'launcher', 'aria-haspopup': 'dialog' },
          el('span', { class: 'logo', 'aria-hidden': 'true' }, 'AU'),
          t.launcherLabel,
        );
        trigger.addEventListener('click', () => this.open());
        node = trigger;
        this.input = undefined;
      } else {
        const input = el('input', {
          id: 'au-bar-q',
          type: 'search',
          autocomplete: 'off',
          maxlength: '1000',
          placeholder: t.barPlaceholder,
        });
        if (prevVal) input.value = prevVal;
        const form = el(
          'form',
          { class: 'bar', role: 'search', 'aria-label': t.barAria },
          el('label', { for: 'au-bar-q', class: 'sr-only' }, t.barLabel),
          el('span', { class: 'logo', 'aria-hidden': 'true' }, 'AU'),
          input,
          el('button', { type: 'submit', class: 'btn primary', 'aria-haspopup': 'dialog' }, t.barAsk),
        );
        form.addEventListener('submit', (e) => {
          e.preventDefault();
          this.open(input.value);
        });
        trigger = input;
        node = form;
        this.input = input;
      }
      trigger.addEventListener('focus', preload, { once: true });
      trigger.addEventListener('pointerenter', preload, { once: true });
      const wrap = el('div', bcp ? { class: 'au-trigger', lang: bcp } : { class: 'au-trigger' }, node);
      this.trigger = trigger;
      root.prepend(wrap);
      if (!this.status.isConnected) root.append(this.status, this.container);
    }

    preload(): Promise<DrawerModule> {
      return (this.drawerP ||= load().then(
        (d) => (this.drawer = d),
        (e) => {
          this.drawerP = undefined;
          throw e;
        },
      ));
    }

    async open(query = '') {
      this.reqId++;
      this.initial = query.trim().slice(0, 1000);
      this.isOpen = true;
      this.trigger.setAttribute('aria-busy', 'true');
      try {
        await this.preload();
        this.renderDrawer();
      } catch {
        this.isOpen = false;
        this.status.textContent = strings(this.langPref).loadError;
      } finally {
        this.trigger.removeAttribute('aria-busy');
      }
    }

    close() {
      this.isOpen = false;
      this.renderDrawer();
      if (this.input) this.input.value = '';
      this.trigger.focus();
    }

    private renderDrawer() {
      if (!this.drawer || !this.container) return;
      const props: DrawerProps = {
        host: this,
        apiBase: this.apiBase,
        lang: this.langPref,
        sessionId: this.sessionId,
        open: this.isOpen,
        initialQuery: this.initial,
        requestId: this.reqId,
        onClose: () => this.close(),
      };
      this.drawer.render(this.container, props);
    }
  }

  customElements.define(tag, AuAiAssistant);
  return AuAiAssistant;
}
