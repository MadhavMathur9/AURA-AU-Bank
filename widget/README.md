# @aubank/discovery-assistant

`<au-ai-assistant>` — AURA embeddable Web Component (Preact + TS, Shadow DOM).

## Script-tag embed (CDN)

`npm run build` prints the exact snippet (hash also in `dist/sri.json`):

```html
<script async src="https://cdn.example.com/au-guide/0.1.0/au-ai-assistant.js"
        integrity="sha384-â€¦" crossorigin="anonymous"></script>
<au-ai-assistant api-base="https://api.example.com" mode="bar" lang="auto"></au-ai-assistant>
```

Attributes: `api-base` (backend origin), `mode="bar|launcher"`, `lang="auto|en|hi-Deva|hi-Latn"`.
Deploy `dist/cdn/au-ai-assistant.js` and `dist/cdn/au-ai-drawer.js` side by side (versioned, immutable path).

Events (on the host; `bubbles`, `composed`; structural fields only, never user text):
`au_ai_citation_clicked {turn_id,index,url}`, `au_ai_escalated {turn_id,route}`,
`au_ai_language_switched {from,to}`.

## npm

```js
import '@aubank/discovery-assistant'; // registers <au-ai-assistant>; drawer is a lazy chunk
```

Preact is a dependency (external in `dist/npm`). Your bundler handles chunking/SRI.

## Build outputs

| file | what |
|---|---|
| `dist/cdn/au-ai-assistant.js` | IIFE loader: custom element, search bar/launcher, styles (~4 KB gz, budget 35 KB enforced) |
| `dist/cdn/au-ai-drawer.js` | IIFE drawer (Preact + UI), loaded on first click/submit, prefetched on focus/hover |
| `dist/npm/*` | ESM entry + code-split drawer |
| `dist/sri.json` | SHA-384 + sizes for all files |

### SRI chain

The drawer is built first; the loader build reads it and bakes its SHA-384 and filename in as
constants. At runtime the loader injects `<script src="au-ai-drawer.js" integrity="sha384-â€¦"
crossorigin="anonymous">` (copying the loader's `nonce`, if any). So the single hash on the
loader tag transitively pins every byte executed. `scripts/postbuild.mjs` fails the build if the
loader doesn't embed the current drawer hash or exceeds 35 KB gzipped.

## CSP notes

No inline scripts, `eval`, `new Function`, no `innerHTML` use (answers are built as VNodes/text nodes), no external fonts, cookies or web storage.
Styles use constructable stylesheets (`adoptedStyleSheets`, not governed by `style-src`); older
browsers fall back to a JS-created `<style>` in the shadow root, which needs `style-src 'unsafe-inline'`
(or a hash). Minimal host policy:

```
script-src 'self' https://cdn.example.com;   # or 'nonce-â€¦' 'strict-dynamic'
connect-src https://api.example.com;
```

Requests use `credentials: 'omit'`; the session id is an in-memory `crypto.randomUUID()`.
Voice input needs `microphone` permission (Permissions-Policy) on the host page.

## Dev

`npm run dev` (demo page `index.html` â†’ backend at `http://127.0.0.1:8000`), `npm test`, `npm run build`.
