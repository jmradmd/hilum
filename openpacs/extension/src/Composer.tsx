import { useEffect, useRef, useState } from 'react';
import fixture from './audio/prior-compare-hang.wav';

export function Composer({ submit, busy, onError }) {
  const [text, setText] = useState(''),
    [recording, setRecording] = useState(false);
  const refs = useRef({ submit, busy, onError });
  refs.current = { submit, busy, onError };
  const hold = useRef(false),
    generation = useRef(0),
    rec = useRef<MediaRecorder | null>(null);
  const alive = useRef(true),
    file = useRef<HTMLInputElement>(null);
  const limit = useRef<ReturnType<typeof setTimeout>>();
  async function transcribe(blob: Blob) {
    if (blob.size === 0 || blob.size > 8 * 1024 * 1024)
      throw Error('Choose an audio clip up to 8 MiB.');
    const response = await fetch('/asr/v1/transcribe', {
      method: 'POST',
      body: blob,
      headers: { 'Content-Type': blob.type || 'audio/wav' },
      signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) throw Error('Transcription unavailable (HTTP ' + response.status + ').');
    const { text } = await response.json();
    if (!text?.trim()) throw Error('No speech detected.');
    if (alive.current) {
      setText(text);
      await refs.current.submit(text);
    }
  }
  function stop() {
    hold.current = false;
    generation.current++;
    clearTimeout(limit.current);
    if (rec.current?.state === 'recording') rec.current.stop();
  }
  async function start() {
    if (hold.current || rec.current || refs.current.busy) return;
    hold.current = true;
    const token = ++generation.current;
    let stream: MediaStream | undefined;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!hold.current || generation.current !== token || !alive.current) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }
      const mime = ['audio/webm;codecs=opus', 'audio/mp4'].find((t) =>
        MediaRecorder.isTypeSupported(t)
      );
      if (!mime) throw Error('This browser cannot record supported audio.');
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
          void transcribe(new Blob(chunks, { type: mime })).catch(refs.current.onError);
        }
      };
      recorder.start();
      setRecording(true);
      limit.current = setTimeout(stop, 29500);
    } catch (e) {
      stream?.getTracks().forEach((t) => t.stop());
      hold.current = false;
      rec.current = null;
      refs.current.onError(e);
    }
  }
  useEffect(() => {
    alive.current = true;
    const down = (e: KeyboardEvent) => {
      if (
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
  return (
    <div className="composer">
      <label htmlFor="openpacs-input">Ask or adjust the viewer</label>
      <textarea
        id="openpacs-input"
        rows={2}
        value={text}
        onChange={(e) => setText(e.target.value)}
      />
      <div className="actions">
        <button
          disabled={busy}
          onClick={async () => {
            try {
              const r = await fetch(fixture);
              if (!r.ok) throw Error('Audio sample unavailable.');
              await transcribe(new Blob([await r.arrayBuffer()], { type: 'audio/wav' }));
            } catch (e) {
              onError(e);
            }
          }}
        >
          Play WAV command
        </button>
        <button disabled={busy} onClick={() => file.current?.click()}>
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
            if (f) void transcribe(new Blob([f], { type: 'audio/wav' })).catch(onError);
          }}
        />
      </div>
      <div className="actions">
        <button
          aria-label="Hold to talk"
          aria-pressed={recording}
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
          {recording ? 'Listening…' : 'Hold to talk'}
        </button>
        <button className="primary" disabled={busy || !text.trim()} onClick={() => submit(text)}>
          Send
        </button>
      </div>
    </div>
  );
}
