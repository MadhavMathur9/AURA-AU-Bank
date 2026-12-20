import { render } from 'preact';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { VoiceRecorder } from '../src/components/VoiceRecorder';
import { strings } from '../src/i18n';

const t = strings('en');

function setupMediaMocks(opts: { supportedMimes?: string[]; rms?: number; getUserMediaReject?: boolean } = {}) {
  const tracks = [{ stop: vi.fn() }];
  const stream = { getTracks: () => tracks } as unknown as MediaStream;
  const getUserMedia = opts.getUserMediaReject
    ? vi.fn(async () => {
        throw new Error('denied');
      })
    : vi.fn(async () => stream);

  vi.stubGlobal('navigator', {
    mediaDevices: { getUserMedia },
  });

  const supported = new Set(opts.supportedMimes ?? ['audio/webm;codecs=opus']);
  let lastRecorder: FakeMediaRecorder | undefined;
  class FakeMediaRecorder {
    static isTypeSupported = vi.fn((m: string) => supported.has(m));
    state: 'inactive' | 'recording' = 'inactive';
    mimeType: string;
    ondataavailable?: (e: { data: Blob }) => void;
    onstop?: () => void;
    constructor(_stream: MediaStream, options: { mimeType: string }) {
      this.mimeType = options.mimeType;
      lastRecorder = this;
    }
    start() {
      this.state = 'recording';
    }
    stop() {
      this.state = 'inactive';
      this.ondataavailable?.({ data: new Blob(['audio-bytes'], { type: this.mimeType }) });
      this.onstop?.();
    }
  }
  vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

  const rms = opts.rms ?? 0.1;
  class FakeAudioContext {
    createAnalyser() {
      return {
        fftSize: 1024,
        getFloatTimeDomainData(buf: Float32Array) {
          buf.fill(rms);
        },
      };
    }
    createMediaStreamSource() {
      return { connect: vi.fn() };
    }
    close() {
      return Promise.resolve();
    }
  }
  vi.stubGlobal('AudioContext', FakeAudioContext);

  return {
    tracks,
    getUserMedia,
    getRecorder: () => lastRecorder,
  };
}

afterEach(() => {
  document.body.replaceChildren();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('VoiceRecorder', () => {
  it('renders nothing when MediaRecorder is unavailable', () => {
    vi.stubGlobal('MediaRecorder', undefined);
    const el = document.createElement('div');
    render(<VoiceRecorder apiBase="http://api.test" t={t} onTranscript={vi.fn()} onStatus={vi.fn()} onError={vi.fn()} />, el);
    expect(el.querySelector('button')).toBeNull();
  });

  it('supports iOS Safari audio/mp4 and sends speech.mp4 to transcribe', async () => {
    vi.useFakeTimers();
    const { tracks, getRecorder } = setupMediaMocks({ supportedMimes: ['audio/mp4'], rms: 0.2 });
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      const fd = init?.body as FormData;
      const file = fd.get('audio') as File;
      expect(file.name).toBe('speech.mp4');
      expect(file.type).toBe('audio/mp4');
      return Response.json({ transcript: 'Fixed deposit rates', detected_language: 'en', pii_masked: false });
    });
    vi.stubGlobal('fetch', fetchMock);

    const onTranscript = vi.fn();
    const onStatus = vi.fn();
    const onError = vi.fn();
    const el = document.createElement('div');
    document.body.append(el);
    render(<VoiceRecorder apiBase="http://api.test" t={t} onTranscript={onTranscript} onStatus={onStatus} onError={onError} />, el);

    const btn = el.querySelector<HTMLButtonElement>('button.mic')!;
    btn.click();
    await vi.waitFor(() => expect(onStatus).toHaveBeenCalledWith(t.listening));
    expect(getRecorder()?.mimeType).toBe('audio/mp4');

    // Advance past 100ms VAD tick so speech is detected, then click stop
    await vi.advanceTimersByTimeAsync(150);
    btn.click();

    await vi.waitFor(() => expect(onTranscript).toHaveBeenCalledWith('Fixed deposit rates'));
    expect(onStatus).toHaveBeenCalledWith(t.transcriptReady);
    expect(onError).not.toHaveBeenCalled();
    expect(tracks[0].stop).toHaveBeenCalled();
  });

  it('reports micDenied, unsupported mimeType, and noSpeech via onError', async () => {
    setupMediaMocks({ getUserMediaReject: true });
    const onError = vi.fn();
    const el = document.createElement('div');
    document.body.append(el);
    render(<VoiceRecorder apiBase="http://api.test" t={t} onTranscript={vi.fn()} onStatus={vi.fn()} onError={onError} />, el);

    el.querySelector<HTMLButtonElement>('button.mic')!.click();
    await vi.waitFor(() => expect(onError).toHaveBeenCalledWith(t.micDenied));

    onError.mockClear();
    setupMediaMocks({ supportedMimes: [] });
    el.querySelector<HTMLButtonElement>('button.mic')!.click();
    await vi.waitFor(() => expect(onError).toHaveBeenCalledWith(t.voiceError));

    onError.mockClear();
    setupMediaMocks({ supportedMimes: ['audio/webm'], rms: 0 });
    const btn = el.querySelector<HTMLButtonElement>('button.mic')!;
    btn.click();
    await vi.waitFor(() => expect(btn.getAttribute('aria-pressed')).toBe('true'));
    btn.click();
    await vi.waitFor(() => expect(onError).toHaveBeenCalledWith(t.noSpeech));
  });

  it('aborts in-flight transcription request on unmount', async () => {
    vi.useFakeTimers();
    setupMediaMocks({ supportedMimes: ['audio/webm'], rms: 0.2 });
    let capturedSignal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn((_url: string, init?: RequestInit) => {
        capturedSignal = init?.signal ?? undefined;
        return new Promise<Response>(() => {});
      }),
    );

    const onError = vi.fn();
    const el = document.createElement('div');
    document.body.append(el);
    render(<VoiceRecorder apiBase="http://api.test" t={t} onTranscript={vi.fn()} onStatus={vi.fn()} onError={onError} />, el);

    const btn = el.querySelector<HTMLButtonElement>('button.mic')!;
    btn.click();
    await vi.waitFor(() => expect(btn.getAttribute('aria-pressed')).toBe('true'));
    await vi.advanceTimersByTimeAsync(150);
    btn.click();

    await vi.waitFor(() => expect(capturedSignal).toBeDefined());
    expect(capturedSignal!.aborted).toBe(false);

    render(null, el);
    await vi.waitFor(() => expect(capturedSignal!.aborted).toBe(true));
    expect(onError).not.toHaveBeenCalled();
  });
});
