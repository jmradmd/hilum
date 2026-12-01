import { useEffect, useRef, useState } from 'react';
import fixture from './audio/prior-compare-hang.wav';

const SAMPLE_HINT =
  'The sample voice command hangs the Liver MRI with its prior (Case D). Open Case D to play it, or use Hold to talk.';

class VoiceError extends Error {}

/** Turn microphone and transcription failures into a plain next step. */
function voiceError(e: unknown) {
  if (e instanceof VoiceError) return e;
  const name = (e as { name?: string })?.name ?? '';
  if (name === 'NotAllowedError' || name === 'SecurityError')
    return new VoiceError('Microphone is blocked. Allow it for this site or use Upload WAV.');
  if (name === 'NotFoundError' || name === 'OverconstrainedError')
    return new VoiceError('No microphone found. Use Upload WAV instead.');
  if (name === 'NotReadableError' || name === 'AbortError')
    return new VoiceError('The microphone is in use by another app. Close it and try again.');
  if (name === 'TimeoutError') return new VoiceError('Voice transcription took too long. Try again.');
  if (name === 'NotSupportedError')
    return new VoiceError('Voice capture is not supported in this browser. Use Upload WAV instead.');
  return new VoiceError('Voice input is unavailable right now. Type the command instead.');
}

export function Composer({
  submit,
  busy,
  onError,
  onHint,
  modality,
  visible,
}: {
  submit: (text: string, origin?: 'typed' | 'asr') => Promise<boolean>;
  busy: boolean;
  onError: (e: unknown) => void;
  onHint: (text: string) => void;
  modality: string;
  visible: boolean;
}) {
  const [text, setText] = useState(''),
    [recording, setRecording] = useState(false),
    [transcribing, setTranscribing] = useState(false);
  const refs = useRef({ submit, busy, onError, visible });
  refs.current = { submit, busy, onError, visible };
  const hold = useRef(false),
    generation = useRef(0),
    rec = useRef<MediaRecorder | null>(null),
    working = useRef(false);
  const alive = useRef(true),
    file = useRef<HTMLInputElement>(null);
  const limit = useRef<ReturnType<typeof setTimeout>>();
  const locked = busy || transcribing;

  async function send(value: string, origin: 'typed' | 'asr' = 'typed') {
    if (await refs.current.submit(value, origin)) {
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
  function stop() {
    hold.current = false;
    generation.current++;
    clearTimeout(limit.current);
    if (rec.current?.state === 'recording') rec.current.stop();
  }
  async function start() {
    if (hold.current || rec.current || refs.current.busy || working.current) return;
    hold.current = true;
    const token = ++generation.current;
    let stream: MediaStream | undefined;
    try {
      if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === 'undefined')
        throw Object.assign(new Error('unsupported'), { name: 'NotSupportedError' });
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!hold.current || generation.current !== token || !alive.current) {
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
        hold.current = false;
        clearTimeout(limit.current);
        if (alive.current) {
          setRecording(false);
          void voice(async () => new Blob(chunks, { type: mime }));
        }
      };
      recorder.start();
      setRecording(true);
      limit.current = setTimeout(stop, 29500);
    } catch (e) {
      stream?.getTracks().forEach((t) => t.stop());
      hold.current = false;
      rec.current = null;
      refs.current.onError(voiceError(e));
    }
  }
  useEffect(() => {
    alive.current = true;
    const down = (e: KeyboardEvent) => {
      if (
        !refs.current.visible ||
        e.code !== 'Backquote' ||
        e.repeat ||
        (e.target as Element)?.closest?.('input,textarea,select,[contenteditable=true]')
      )
        return;
      e.preventDefault();
      void start();
    };
    const up = (e: KeyboardEvent) => {
      if (e.code === 'Backquote' && hold.current) {
        e.preventDefault();
        stop();
      }
    };
    window.addEventListener('keydown', down);
    window.addEventListener('keyup', up);
    window.addEventListener('blur', stop);
    return () => {
      alive.current = false;
      stop();
      window.removeEventListener('keydown', down);
      window.removeEventListener('keyup', up);
      window.removeEventListener('blur', stop);
    };
  }, []);
  useEffect(() => {
    if (!visible && hold.current) stop();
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
      <small className="composer-hint">Enter to send · Shift+Enter for a new line</small>
      <div className="actions composer-primary">
        <button
          aria-label="Hold to talk"
          aria-pressed={recording}
          disabled={locked && !recording}
          onPointerDown={(e) => {
            e.currentTarget.setPointerCapture(e.pointerId);
            void start();
          }}
          onPointerUp={stop}
          onPointerCancel={stop}
          onKeyDown={(e) => {
            if ([' ', 'Enter'].includes(e.key)) {
              e.preventDefault();
              void start();
            }
          }}
          onKeyUp={(e) => {
            if ([' ', 'Enter'].includes(e.key)) stop();
          }}
        >
          {recording ? 'Listening…' : transcribing ? 'Transcribing…' : 'Hold to talk'}
        </button>
        <button className="primary" disabled={locked || !text.trim()} onClick={() => send(text)}>
          Send
        </button>
      </div>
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
    </div>
  );
}
