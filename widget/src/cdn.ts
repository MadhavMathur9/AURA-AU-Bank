import { defineAssistant } from './element';
import type { DrawerModule } from './types';

declare const __DRAWER_FILE__: string;
declare const __DRAWER_SRI__: string;

const KEY = Symbol.for('au-ai-assistant.drawer');
const self = document.currentScript as HTMLScriptElement | null;
const base = self?.src || location.href;

// CDN loader: fetch the drawer with the SHA-384 baked in at build time, so the whole
// chain is integrity-pinned by the single SRI hash on this loader's <script> tag.
defineAssistant(
  () =>
    new Promise<DrawerModule>((resolve, reject) => {
      const g = globalThis as unknown as Record<symbol, DrawerModule | undefined>;
      if (g[KEY]) return resolve(g[KEY]!);
      const s = document.createElement('script');
      s.src = new URL(__DRAWER_FILE__, base).href;
      s.integrity = __DRAWER_SRI__;
      s.crossOrigin = 'anonymous';
      s.async = true;
      if (self?.nonce) s.nonce = self.nonce;
      s.onload = () => (g[KEY] ? resolve(g[KEY]!) : reject(new Error('drawer missing')));
      s.onerror = () => {
        s.remove();
        reject(new Error('drawer failed to load'));
      };
      document.head.append(s);
    }),
);
