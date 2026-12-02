import { useEffect, useRef, useState } from 'react';
import fixture from './audio/prior-compare-hang.wav';

const SAMPLE_HINT =
  'The sample voice command hangs the Liver MRI with its prior (Case D). Open Case D to play it, or click Talk.';

class VoiceError extends Error {}

/** Failures that mean this device cannot capture voice at all, so Talk is withdrawn. */
const NO_MIC_ERRORS = new Set(['NotFoundError', 'DevicesNotFoundError', 'NotSupportedError']);

/** False only when this browser clearly cannot capture voice; unknown stays available. */
function micSupported() {
  return typeof navigator !== 'undefined' && typeof navigator.mediaDevices?.getUserMedia === 'function';
}

/** Turn microphone and transcription failures into a plain next step. */
function voiceError(e: unknown) {
  if (e instanceof VoiceError) return e;
  const name = (e as { name?: string })?.name ?? '';
  if (name === 'NotAllowedError' || name === 'SecurityError')
    return new VoiceError('Microphone is blocked. Allow it for this site or type the command instead.');
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || name === 'OverconstrainedError')
    return new VoiceError('No microphone found. Type the command instead.');
  if (name === 'NotReadableError' || name === 'AbortError')
    return new VoiceError('The microphone is in use by another app. Close it and try again.');
  if (name === 'TimeoutError') return new VoiceError('Voice transcription took too long. Try again.');
  if (name === 'NotSupportedError')
    return new VoiceError('Voice capture is not supported in this browser. Type the command instead.');
  return new VoiceError('Voice input is unavailable right now. Type the command instead.');
}

/** Drops an optional leading "Agent," wake word; the clinical text after it is kept as spoken. */
export function stripWakeWord(text: string) {
  return text.replace(/^\s*agent[,:\s]+/i, '');
}

export function Composer({
  submit,
  busy,
  onError,
  onHint,
  modality,
  visible,
  devTools = true,
}: {
  submit: (text: string, origin?: 'typed' | 'asr') => Promise<boolean>;
  busy: boolean;
  onError: (e: unknown) => void;
  onHint: (text: string) => void;
  modality: string;
  visible: boolean;
  /** Sample WAV playback and upload; hidden in the embedded /stage cockpit. */
  devTools?: boolean;
}) {
  const [text, setText] = useState(''),
    [recording, setRecording] = useState(false),
    [transcribing, setTranscribing] = useState(false),
    [micAvailable, setMicAvailable] = useState(micSupported);
  const refs = useRef({ submit, busy, onError, visible });
  refs.current = { submit, busy, onError, visible };
  const listening = useRef(false),
    discard = useRef(false),
    generation = useRef(0),
    rec = useRef<MediaRecorder | null>(null),
    working = useRef(false);
  const alive = useRef(true),
    file = useRef<HTMLInputElement>(null);
  const limit = useRef<ReturnType<typeof setTimeout>>();
  const locked = busy || transcribing;

  async function send(value: string, origin: 'typed' | 'asr' = 'typed') {
    const command = stripWakeWord(value).trim();
    if (!command) return;
    if (await refs.current.submit(command, origin)) {
      if (alive.current) setText('');
    }
  }
  async function transcribe(blob: Blob) {
    if (blob.size === 0 || blob.size > 8 * 1024 * 1024)
      throw new VoiceError('Choose an audio clip up to 8 MiB.');
    let response: Response;
    try {
      response = await fetch('/asr/v1/transcribe', {
        method: 'POST',
        body: blob,
        headers: { 'Content-Type': blob.type || 'audio/wav' },
        signal: AbortSignal.timeout(15000),
      });
    } catch (e) {
      throw (e as { name?: string })?.name === 'TimeoutError'
        ? voiceError(e)
        : new VoiceError('Voice transcription is unavailable right now. Type the command instead.');
    }
    if (!response.ok)
      throw new VoiceError('Voice transcription is unavailable right now. Type the command instead.');
    const { text: heard } = await response.json();
    if (!heard?.trim()) throw new VoiceError('No speech detected. Try again closer to the microphone.');
    if (alive.current) {
      setText(heard);
      await send(heard, 'asr');
    }
  }
  /** Keep every voice path single-flight with a visible transcribing state. */
  async function voice(produce: () => Promise<Blob>) {
    if (working.current || refs.current.busy) return;
    working.current = true;
    setTranscribing(true);
    try {
      await transcribe(await produce());
    } catch (e) {
      refs.current.onError(voiceError(e));
    } finally {
      working.current = false;
      if (alive.current) setTranscribing(false);
    }
  }
  /** Ends recording; the clip is transcribed and sent unless `cancel` discards it. */
  function stop(cancel = false) {
    if (!listening.current && !rec.current) return;
    if (cancel) discard.current = true;
    listening.current = false;
    generation.current++;
    clearTimeout(limit.current);
    if (rec.current?.state === 'recording') rec.current.stop();
    else if (alive.current) setRecording(false);
  }
  const cancel = () => stop(true);
  async function start() {
    if (listening.current || rec.current || refs.current.busy || working.current) return;
    listening.current = true;
    discard.current = false;
    const token = ++generation.current;
    setRecording(true);
    let stream: MediaStream | undefined;
    try {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined')
        throw Object.assign(new Error('unsupported'), { name: 'NotSupportedError' });
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!listening.current || generation.current !== token || !alive.current) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      const mime = ['audio/webm;codecs=opus', 'audio/mp4'].find((t) =>
        MediaRecorder.isTypeSupported(t)
      );
      if (!mime) throw Object.assign(new Error('unsupported'), { name: 'NotSupportedError' });
      const recorder = new MediaRecorder(stream, { mimeType: mime });
      rec.current = recorder;
      const chunks: BlobPart[] = [];
      recorder.ondataavailable = (e) => {
        if (e.data.size) chunks.push(e.data);
      };
      recorder.onstop = () => {
        stream?.getTracks().forEach((t) => t.stop());
        rec.current = null;
        listening.current = false;
        clearTimeout(limit.current);
        const dropped = discard.current;
        discard.current = false;
        if (alive.current) {
          setRecording(false);
          if (!dropped) void voice(async () => new Blob(chunks, { type: mime }));
        }
      };
      recorder.start();
      limit.current = setTimeout(() => stop(), 29500);
    } catch (e) {
      stream?.getTracks().forEach((t) => t.stop());
      listening.current = false;
      rec.current = null;
      if (alive.current) {
        setRecording(false);
        if (NO_MIC_ERRORS.has((e as { name?: string })?.name ?? '')) setMicAvailable(false);
      }
      refs.current.onError(voiceError(e));
    }
  }
  /** Click once to listen, click again to send. */
  function toggle() {
    if (listening.current || rec.current) stop();
    else if (micRef.current) void start();
  }
  const micRef = useRef(micAvailable);
  micRef.current = micAvailable;
  // Withdraw Talk only when the browser explicitly lists zero audio inputs; re-check on change.
  useEffect(() => {
    const devices = typeof navigator === 'undefined' ? undefined : navigator.mediaDevices;
    if (!devices || typeof devices.enumerateDevices !== 'function') return;
    let current = true;
    const check = () => {
      devices
        .enumerateDevices()
        .then((list) => {
          if (!current || !Array.isArray(list)) return;
          setMicAvailable(micSupported() && list.some((d) => d.kind === 'audioinput'));
        })
        .catch((err) => console.debug('Microphone device list unavailable:', err));
    };
    check();
    if (typeof devices.addEventListener !== 'function') return () => void (current = false);
    devices.addEventListener('devicechange', check);
    return () => {
      current = false;
      devices.removeEventListener?.('devicechange', check);
    };
  }, []);
  const toggleRef = useRef(toggle);
  toggleRef.current = toggle;
  useEffect(() => {
    alive.current = true;
    const down = (e: KeyboardEvent) => {
      if (!refs.current.visible || e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Escape' && (listening.current || rec.current)) {
        e.preventDefault();
        stop(true);
        return;
      }
      if (e.code === 'KeyM' && e.altKey && !e.ctrlKey && !e.metaKey && !e.repeat) {
        e.preventDefault();
        toggleRef.current();
      }
    };
    // Leaving the window never leaves a hot microphone behind.
    const blur = () => stop(true);
    window.addEventListener('keydown', down);
    window.addEventListener('blur', blur);
    return () => {
      alive.current = false;
      stop(true);
      window.removeEventListener('keydown', down);
      window.removeEventListener('blur', blur);
    };
  }, []);
  useEffect(() => {
    if (!visible) stop(true);
  }, [visible]);
  return (
    <div className="composer">
      <label htmlFor="openpacs-input">Ask or adjust the viewer</label>
      <textarea
        id="openpacs-input"
        rows={2}
        value={text}
        placeholder='Try "Open R GSV", "Lung window" or ask about the chart'
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229)
            return;
          e.preventDefault();
          if (!locked && text.trim()) void send(text);
        }}
      />
      <small className="composer-hint">
        Enter to send · Shift+Enter for a new line{micAvailable ? ' · Alt+M voice' : ''}
      </small>
      <div className="actions composer-primary">
        {(micAvailable || recording) && (
          <button
            className={'mic' + (recording ? ' is-recording' : '')}
            aria-label={recording ? 'Stop and send voice command' : 'Start voice command'}
            aria-pressed={recording}
            disabled={locked && !recording}
            onClick={toggle}
          >
            {recording ? 'Stop & send' : transcribing ? 'Transcribing…' : 'Talk'}
          </button>
        )}
        <button className="primary" disabled={locked || recording || !text.trim()} onClick={() => send(text)}>
          Send
        </button>
      </div>
      {recording && (
        <div className="voice-status" role="status">
          <span>Listening · click mic to send</span>
          <button className="link" onClick={cancel}>
            Cancel
          </button>
        </div>
      )}
      {devTools && (
        <div className="actions composer-voice">
          <button
            disabled={locked || recording}
            onClick={() => {
              if (modality && modality.toUpperCase() !== 'MR') {
                onHint(SAMPLE_HINT);
                return;
              }
              void voice(async () => {
                const r = await fetch(fixture);
                if (!r.ok) throw new VoiceError('Audio sample unavailable.');
                return new Blob([await r.arrayBuffer()], { type: 'audio/wav' });
              });
            }}
          >
            Play WAV command
          </button>
          <button disabled={locked || recording} onClick={() => file.current?.click()}>
            Upload WAV
          </button>
          <input
            hidden
            ref={file}
            type="file"
            accept=".wav,audio/wav,audio/x-wav"
            onChange={(e) => {
              const f = e.target.files?.[0];
              e.target.value = '';
              if (f) void voice(async () => new Blob([f], { type: 'audio/wav' }));
            }}
          />
        </div>
      )}
    </div>
  );
}
