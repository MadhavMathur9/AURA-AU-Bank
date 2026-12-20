/// <reference types="vitest/config" />
import { defineConfig, type Plugin, type UserConfig } from 'vite';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('.', import.meta.url));
const DRAWER_FILE = 'au-ai-drawer.js';
const LOADER_FILE = 'au-ai-assistant.js';

// Host pages may not be UTF-8, and classic scripts are decoded with the page charset, so every
// emitted chunk is made pure ASCII (\uXXXX escapes). Runs after minification, before SRI hashing.
const asciiOnly = (): Plugin => ({
  name: 'ascii-only',
  apply: 'build',
  enforce: 'post',
  generateBundle(_, bundle) {
    for (const chunk of Object.values(bundle))
      if (chunk.type === 'chunk')
        chunk.code = chunk.code.replace(/[\u0080-\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
  },
});

const base: UserConfig = {
  plugins: [asciiOnly()],
  oxc: { jsx: { runtime: 'automatic', importSource: 'preact' } },
  define: { 'process.env.NODE_ENV': '"production"' },
  test: { environment: 'jsdom', include: ['test/**/*.test.{ts,tsx}'] },
};

// Three builds (see package.json "build"):
//  drawer -> dist/cdn/au-ai-drawer.js   (IIFE: Preact + App, registers itself under a Symbol key)
//  loader -> dist/cdn/au-ai-assistant.js (IIFE: custom element; drawer URL + SHA-384 baked in)
//  npm    -> dist/npm/index.js + lazy drawer chunk (ESM, preact external)
export default defineConfig(({ mode }) => {
  if (mode === 'drawer' || mode === 'loader') {
    const isDrawer = mode === 'drawer';
    const define: Record<string, string> = { ...base.define };
    if (!isDrawer) {
      const code = readFileSync(`${root}dist/cdn/${DRAWER_FILE}`);
      const sri = 'sha384-' + createHash('sha384').update(code).digest('base64');
      define.__DRAWER_FILE__ = JSON.stringify(DRAWER_FILE);
      define.__DRAWER_SRI__ = JSON.stringify(sri);
    }
    return {
      ...base,
      define,
      build: {
        outDir: 'dist/cdn',
        emptyOutDir: isDrawer,
        target: 'es2022',
        sourcemap: false,
        lib: {
          entry: isDrawer ? 'src/drawer-cdn.ts' : 'src/cdn.ts',
          formats: ['iife'],
          name: isDrawer ? 'AuAiDrawer' : 'AuAiAssistant',
          fileName: () => (isDrawer ? DRAWER_FILE : LOADER_FILE),
        },
      },
    };
  }
  if (mode === 'npm') {
    return {
      ...base,
      define: {},
      build: {
        outDir: 'dist/npm',
        emptyOutDir: true,
        target: 'es2022',
        lib: { entry: 'src/index.ts', formats: ['es'], fileName: () => 'index.js' },
        rollupOptions: { external: [/^preact(\/.*)?$/] },
      },
    };
  }
  return base;
});
