import { useEffect, useRef, useState } from 'preact/hooks';
import { transcribe } from '../api';
import type { Strings } from '../i18n';

const MAX_MS = 60_000;
const MAX_BYTES = 2 * 1024 * 1024;
const SILENCE_MS = 1500;
const NO_SPEECH_MS = 8000;
const RMS_THRESHOLD = 0.02;

interface Props {
  apiBase: string;
  t: Strings;
  onTranscript(text: string): void;
  onStatus(msg: string): void;
  onError?(msg: string): void;
}

const MIME_TYPES = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4;codecs=mp4a.40.2', 'audio/mp4'];

/** Push-to-talk recorder: webm/opus or mp4, <=60 s, RMS VAD auto-stop. Transcript is only placed in the input, never sent. */
export function VoiceRecorder({ apiBase, t, onTranscript, onStatus, onError }: Props) {
  const [state, setState] = useState<'idle' | 'rec' | 'busy'>('idle');
  const stopRef = useRef<((cancel?: boolean) => void) | undefined>(undefined);
  const abortRef = useRef<AbortController | undefined>(undefined);
  const mountedRef = useRef(true);
  const reportError = onError ?? onStatus;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      stopRef.current?.(true);
      abortRef.current?.abort();
    };
  }, []);

  const supported =
    typeof MediaRecorder !== 'undefined' && typeof navigator !== 'undefined' && !!navigator.mediaDevices?.getUserMedia;
  if (!supported) return null;

  const start = async () => {
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
    } catch {
      if (mountedRef.current) reportError(t.micDenied);
      return;
    }
    if (!mountedRef.current) {
      stream.getTracks().forEach((tr) => tr.stop());
      return;
    }
    const mimeType = MIME_TYPES.find((m) => MediaRecorder.isTypeSupported(m));
    if (!mimeType) {
      stream.getTracks().forEach((tr) => tr.stop());
      reportError(t.voiceError);
      return;
    }
    const rec = new MediaRecorder(stream, { mimeType, audioBitsPerSecond: 24000 });
    const parts: Blob[] = [];
    const ctx = new AudioContext();
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 1024;
    ctx.createMediaStreamSource(stream).connect(analyser);
    const buf = new Float32Array(analyser.fftSize);
    const t0 = performance.now();
    let lastVoice = t0;
    let heard = false;
    let cancelled = false;

    const stop = (cancel = false) => {
      cancelled ||= cancel;
      if (rec.state !== 'inactive') rec.stop();
    };
    // Voice activity detection: stop after trailing silence, or if nothing is said at all.
    const tick = setInterval(() => {
      analyser.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const now = performance.now();
      if (Math.sqrt(sum / buf.length) > RMS_THRESHOLD) {
        heard = true;
        lastVoice = now;
      }
      if (now - t0 > MAX_MS || (heard && now - lastVoice > SILENCE_MS) || (!heard && now - t0 > NO_SPEECH_MS)) stop();
    }, 100);

    rec.ondataavailable = (e) => e.data.size && parts.push(e.data);
    rec.onstop = async () => {
      clearInterval(tick);
      stream.getTracks().forEach((tr) => tr.stop());
      ctx.close().catch(() => {});
      stopRef.current = undefined;
      if (cancelled || !mountedRef.current) return;
      const blob = new Blob(parts, { type: rec.mimeType || mimeType });
      if (!heard || !blob.size) {
        setState('idle');
        reportError(t.noSpeech);
        return;
      }
      if (blob.size > MAX_BYTES) {
        setState('idle');
        reportError(t.voiceError);
        return;
      }
      setState('busy');
      onStatus(t.transcribing);
      const ac = new AbortController();
      abortRef.current = ac;
      try {
        const r = await transcribe(apiBase, blob, ac.signal);
        if (!mountedRef.current || ac.signal.aborted) return;
        onTranscript(r.transcript || '');
        onStatus(t.transcriptReady);
      } catch {
        if (!mountedRef.current || ac.signal.aborted) return;
        reportError(t.voiceError);
      } finally {
        if (abortRef.current === ac) abortRef.current = undefined;
        if (mountedRef.current) setState('idle');
      }
    };
    rec.start(250);
    stopRef.current = stop;
    setState('rec');
    onStatus(t.listening);
  };

  const rec = state === 'rec';
  return (
    <button
      type="button"
      class={`icon mic${rec ? ' rec' : ''}`}
      aria-pressed={rec}
      aria-label={rec ? t.stopRec : t.startRec}
      disabled={state === 'busy'}
      onClick={() => (rec ? stopRef.current?.() : start())}
    >
      <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" focusable="false">
        <path
          fill="currentColor"
          d="M12 14a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V21h2v-3.08A7 7 0 0 0 19 11h-2z"
        />
      </svg>
    </button>
  );
}
