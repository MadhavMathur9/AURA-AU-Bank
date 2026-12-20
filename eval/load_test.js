// AU-Guide k6 spike test: ramp 50 -> 500 VUs against POST /v1/query (SSE).
//
//   k6 run -e BASE_URL=https://staging.example.com eval/load_test.js
//
// NOTE: k6 is not installed in the development environment, so this script has not
// been executed here; eval/load_test.py runs a smaller equivalent ramp locally.
// k6's http.post buffers the entire SSE response body before exposing res.body, so true
// first-`token` SSE TTFT cannot be measured inside k6. Instead, `au_ttft_ms` records
// `res.timings.waiting` (HTTP TTFB: headers + initial `meta` SSE event) as a lower-bound
// proxy, and `au_full_response_ms` records `res.timings.duration`. Use `eval/load_test.py`
// for true streaming first-`token` TTFT. HTTP 429 is treated as graceful rate limiting.
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

const BASE_URL = __ENV.BASE_URL || 'http://localhost:8010';

const ttft = new Trend('au_ttft_ms', true);
const fullResponse = new Trend('au_full_response_ms', true);
const rateLimited = new Counter('au_rate_limited_429');
const errorRate = new Rate('au_errors_excl_429');
const sseComplete = new Rate('au_sse_done_event');

const QUERIES = [
  'What is the minimum balance for a savings account?',
  'What are the fixed deposit interest rates for senior citizens?',
  'What is the annual fee of the credit card?',
  'home loan ki byaj dar kya hai?',
  'बचत खाते में न्यूनतम बैलेंस कितना है?',
  'Compare the savings account and the salary account',
  'What are the NEFT charges?',
  'How can I block my debit card?',
];

export const options = {
  scenarios: {
    spike: {
      executor: 'ramping-vus',
      startVUs: 50,
      stages: [
        { duration: '30s', target: 50 },
        { duration: '60s', target: 500 },
        { duration: '60s', target: 500 },
        { duration: '30s', target: 50 },
        { duration: '15s', target: 0 },
      ],
      gracefulRampDown: '15s',
    },
  },
  thresholds: {
    au_ttft_ms: ['p(95)<800'],
    au_full_response_ms: ['p(95)<2800'],
    au_errors_excl_429: ['rate<0.01'],
    au_sse_done_event: ['rate>0.99'],
  },
};

const hasRetryAfter = (headers) =>
  Object.keys(headers || {}).some((k) => k.toLowerCase() === 'retry-after' && Boolean(headers[k]));

export default function () {
  const sessionId = `k6-${__VU}-${__ITER}`;
  const body = JSON.stringify({
    session_id: sessionId,
    query: QUERIES[(__VU + __ITER) % QUERIES.length],
    language_pref: 'auto',
    history: [],
  });
  const res = http.post(`${BASE_URL}/v1/query`, body, {
    headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
    timeout: '30s',
    tags: { name: 'v1_query' },
  });

  if (res.status === 429) {
    rateLimited.add(1);
    errorRate.add(false);
    check(res, { 'rate limited has Retry-After': (r) => hasRetryAfter(r.headers) });
    sleep(1);
    return;
  }
  const ok = res.status === 200;
  const done = ok && typeof res.body === 'string' && res.body.includes('event: done');
  const streamErr = ok && typeof res.body === 'string' && res.body.includes('event: error');
  errorRate.add(!ok || streamErr || !done);
  if (ok) {
    sseComplete.add(done);
    // HTTP TTFB proxy (headers + initial `meta` event); see file header for streaming TTFT caveat.
    ttft.add(res.timings.waiting);
    fullResponse.add(res.timings.duration);
  }
  check(res, { 'status 200': (r) => r.status === 200, 'sse done': () => done });
  sleep(1);
}
