// Post-build: size budget + SHA-384 SRI manifest + embed snippet.
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { gzipSync } from 'node:zlib';

const LOADER_BUDGET = 35 * 1024;
const dist = new URL('../dist/', import.meta.url);
const pkg = JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8'));

const info = (rel) => {
  const buf = readFileSync(new URL(rel, dist));
  return {
    bytes: buf.length,
    gzip: gzipSync(buf, { level: 9 }).length,
    integrity: 'sha384-' + createHash('sha384').update(buf).digest('base64'),
  };
};
const kb = (n) => (n / 1024).toFixed(2) + ' KB';

const loader = info('cdn/au-ai-assistant.js');
const drawer = info('cdn/au-ai-drawer.js');
const npm = Object.fromEntries(readdirSync(new URL('npm/', dist)).map((f) => [f, info('npm/' + f)]));

let failed = false;
if (loader.gzip > LOADER_BUDGET) {
  console.error(`✖ loader is ${kb(loader.gzip)} gzipped (budget ${kb(LOADER_BUDGET)})`);
  failed = true;
}
// The loader must pin the exact drawer bytes it will inject.
if (!readFileSync(new URL('cdn/au-ai-assistant.js', dist), 'utf8').includes(drawer.integrity)) {
  console.error('✖ loader does not embed the current drawer SRI hash (rebuild drawer before loader)');
  failed = true;
}
// Classic scripts are decoded with the host page's charset: all JS must be pure ASCII.
for (const rel of ['cdn/au-ai-assistant.js', 'cdn/au-ai-drawer.js', ...Object.keys(npm).map((f) => 'npm/' + f)]) {
  const i = readFileSync(new URL(rel, dist)).findIndex((b) => b > 0x7f);
  if (i >= 0) {
    console.error(`✖ ${rel} contains non-ASCII byte at offset ${i}`);
    failed = true;
  }
}

writeFileSync(
  new URL('sri.json', dist),
  JSON.stringify({ version: pkg.version, 'au-ai-assistant.js': loader, 'au-ai-drawer.js': drawer, npm }, null, 2) + '\n',
);

console.log('\nAURA widget build');
console.log(`  loader  au-ai-assistant.js  ${kb(loader.bytes).padStart(10)}  gzip ${kb(loader.gzip)}`);
console.log(`  drawer  au-ai-drawer.js     ${kb(drawer.bytes).padStart(10)}  gzip ${kb(drawer.gzip)}`);
for (const [f, i] of Object.entries(npm)) console.log(`  npm     ${f.padEnd(20)}${kb(i.bytes).padStart(10)}  gzip ${kb(i.gzip)}`);
console.log('\nEmbed snippet:\n');
console.log(
  `<script async src="https://cdn.example.com/au-guide/${pkg.version}/au-ai-assistant.js"\n` +
    `        integrity="${loader.integrity}" crossorigin="anonymous"></script>\n` +
    `<au-ai-assistant api-base="https://api.example.com" mode="bar" lang="auto"></au-ai-assistant>\n`,
);
if (failed) process.exit(1);
