/**
 * Meeting VIDEO recording — the bot's view of the meeting (the Xvfb display the browser renders
 * into), with the meeting audio muxed in, uploaded as the recording's "video" media file.
 *
 * How it works:
 *   • start()   — ffmpeg x11grab captures the display to a local WebM (VP9, scaled to 1280 wide,
 *                 8 fps: a meeting UI is mostly static, so this stays small and cheap).
 *   • audio()   — the audio recording's own chunks (MediaRecorder WebM/Opus, the same bytes the audio
 *                 sink uploads) are teed into a local file. Concatenated MediaRecorder timeslices are
 *                 one playable WebM.
 *   • stop()    — called when the audio recording stops. It only STARTS the finishing work in the
 *                 background, so the audio's final chunk, the transcript flush and the terminal
 *                 lifecycle event never wait on video.
 *   • settled() — the bot awaits this at the very end of its teardown, after everything else is
 *                 final. Finishing = stop ffmpeg, mux the audio in with a stream copy (the remux also
 *                 writes the cues and duration a seekable player needs), upload the file in ordered
 *                 parts with media_type "video" to the same endpoint as the audio. The server joins
 *                 a recording's parts by plain concatenation, so byte-splitting one finished file
 *                 reproduces it exactly.
 *
 * Time budget: finishing has an overall deadline — VEXA_VIDEO_FINISH_BUDGET_MS (default 120 s) for a
 * graceful end, and, once a SIGTERM arrives, the bot's own force-exit window (BOT_SIGTERM_GRACE_MS,
 * default 20 s) minus a safety margin. Every step is cut off at the deadline (ffmpeg and the mux are
 * killed, uploads time out). An upload that runs out of time is never marked final, so readers keep
 * using the complete audio recording.
 *
 * Why not upload during the meeting, as the audio does: ffmpeg finishes a WebM by going back to its
 * start to write the duration and the seek index, and the server can only append parts, never replace
 * one. Parts sent early would miss that, and the result would not seek. A finished file is small for
 * a meeting view (well under 10 MB a minute) and the upload is local, so the end-of-meeting upload fits.
 *
 * Off when recording is off, when the invocation's captureModes leaves out "video", or when
 * VEXA_VIDEO_RECORDING=0. Every failure is logged and swallowed: video is an extra, it must never
 * cost the meeting its audio, transcript or a clean exit.
 */
import { spawn, type ChildProcess } from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';
import http from 'node:http';
import https from 'node:https';
import type { BotRecordingSink } from './recording.js';

export const VIDEO_PART_BYTES = 8 * 1024 * 1024;
const DEFAULT_BUDGET_MS = 120_000;
const DEFAULT_SIGTERM_GRACE_MS = 20_000;
const SIGTERM_MARGIN_MS = 4_000;           // left for the bot's own last steps before its watchdog fires
const STOP_WAIT_MS = 5_000;
const LATE_AUDIO_WAIT_MS = 1_500;
const UPLOAD_TIMEOUT_MS = 60_000;

type Log = (msg: string) => void;
type Spawn = (cmd: string, args: string[]) => ChildProcess;

/** The invocation fields this module reads (a structural subset of the bot's Invocation). */
export interface VideoInvocation {
  recordingEnabled?: boolean;
  captureModes?: string[] | null;
  recordingUploadUrl?: string;
  internalSecret?: string;
  connectionId?: string;
  meeting_id?: number;
}

/** One upload part: what the server's /internal/recordings/upload needs to fold it in. */
export interface VideoPart {
  seq: number;
  isFinal: boolean;
  bytes: Buffer;
  durationSeconds: number;
}
export type PartPoster = (part: VideoPart, timeoutMs: number) => Promise<void>;

export interface VideoCapture {
  /** Tee one audio-recording chunk into the local audio file. */
  audio(bytes: Uint8Array): void;
  start(): void;
  /** Begin finishing in the background; returns at once. */
  stop(): void;
  /** Resolves when finishing is done or its deadline has passed. Never rejects. */
  settled(): Promise<void>;
}

export function wantsVideo(inv: VideoInvocation, env: NodeJS.ProcessEnv = process.env): boolean {
  if (!inv.recordingEnabled || env.VEXA_VIDEO_RECORDING === '0') return false;
  const modes = inv.captureModes;
  return !Array.isArray(modes) || modes.includes('video');
}

/** ffmpeg arguments for capturing the virtual display to a VP9 WebM. */
export function captureArgs(display: string, out: string): string[] {
  return [
    '-y', '-loglevel', 'error',
    '-f', 'x11grab', '-draw_mouse', '0', '-framerate', '8', '-video_size', '1920x1080', '-i', display,
    '-vf', 'scale=1280:-2',
    '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuv420p', '-crf', '40', '-b:v', '0',
    '-deadline', 'realtime', '-cpu-used', '8', '-row-mt', '1', '-g', '80',
    '-an', out,
  ];
}

/** ffmpeg arguments that put the audio next to the video (stream copy) and write seekable cues. */
export function muxArgs(video: string, audio: string | null, out: string): string[] {
  const inputs = audio ? ['-i', video, '-i', audio] : ['-i', video];
  const maps = audio ? ['-map', '0:v:0', '-map', '1:a:0'] : ['-map', '0:v:0'];
  return ['-y', '-loglevel', 'error', ...inputs, ...maps, '-c', 'copy', out];
}

/** Byte ranges of a file split into upload parts; the last one is final. */
export function partRanges(size: number, partBytes = VIDEO_PART_BYTES): Array<{ seq: number; start: number; end: number; isFinal: boolean }> {
  const count = Math.max(1, Math.ceil(size / partBytes));
  return Array.from({ length: count }, (_, seq) => {
    const start = seq * partBytes;
    return { seq, start, end: Math.min(size, start + partBytes), isFinal: seq === count - 1 };
  });
}

/** The deadline for finishing: the graceful budget, cut short by a SIGTERM's force-exit window. */
export function finishDeadline(stoppedAt: number, signalAt: number | null, env: NodeJS.ProcessEnv = process.env): number {
  const budget = Number(env.VEXA_VIDEO_FINISH_BUDGET_MS) > 0 ? Number(env.VEXA_VIDEO_FINISH_BUDGET_MS) : DEFAULT_BUDGET_MS;
  const grace = Number(env.BOT_SIGTERM_GRACE_MS) > 0 ? Number(env.BOT_SIGTERM_GRACE_MS) : DEFAULT_SIGTERM_GRACE_MS;
  const graceful = stoppedAt + budget;
  return signalAt === null ? graceful : Math.min(graceful, signalAt + grace - SIGTERM_MARGIN_MS);
}

/** The multipart body for one part, in the shape the audio uploader uses plus media_type=video. */
export function partBody(sessionUid: string, meetingId: number, part: VideoPart): { boundary: string; body: Buffer } {
  const boundary = `----DialoVideoPart${Date.now()}${part.seq}`;
  const metadata = JSON.stringify({
    meeting_id: meetingId, session_uid: sessionUid, media_type: 'video', format: 'webm',
    duration_seconds: part.durationSeconds, file_size_bytes: part.bytes.length,
    chunk_seq: part.seq, is_final: part.isFinal,
  });
  const field = (name: string, value: string) =>
    Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="${name}"\r\n\r\n${value}\r\n`);
  return {
    boundary,
    body: Buffer.concat([
      Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json\r\n\r\n${metadata}\r\n`),
      field('media_type', 'video'),
      field('media_format', 'webm'),
      field('chunk_seq', String(part.seq)),
      field('is_final', part.isFinal ? 'true' : 'false'),
      Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="video.${part.seq}.webm"\r\nContent-Type: video/webm\r\n\r\n`),
      part.bytes,
      Buffer.from(`\r\n--${boundary}--\r\n`),
    ]),
  };
}

function httpPoster(url: string, token: string, sessionUid: string, meetingId: number): PartPoster {
  return (part, timeoutMs) => new Promise((resolve, reject) => {
    const { boundary, body } = partBody(sessionUid, meetingId, part);
    const target = new URL(url);
    const transport = target.protocol === 'https:' ? https : http;
    const req = transport.request({
      hostname: target.hostname, port: target.port, path: target.pathname + target.search, method: 'POST',
      headers: { 'Content-Type': `multipart/form-data; boundary=${boundary}`, 'Content-Length': body.length,
                 Authorization: `Bearer ${token}` },
    }, (res) => {
      res.resume();
      res.on('end', () => (res.statusCode && res.statusCode < 300 ? resolve()
        : reject(new Error(`video part ${part.seq} upload answered ${res.statusCode}`))));
    });
    // An overall deadline per request (not an idle timeout): a slow trickle can't outlive the budget.
    const timer = setTimeout(() => req.destroy(new Error(`video part ${part.seq} upload timed out`)), Math.max(1, timeoutMs));
    req.on('close', () => clearTimeout(timer));
    req.on('error', reject);
    req.end(body);
  });
}

/** Run ffmpeg to completion, killing it at the deadline. Resolves to its exit code, or null. */
function run(spawnFn: Spawn, args: string[], timeoutMs: number): Promise<number | null> {
  return new Promise((resolve) => {
    let proc: ChildProcess;
    try { proc = spawnFn('ffmpeg', args); } catch { resolve(null); return; }
    const timer = setTimeout(() => { proc.kill('SIGKILL'); resolve(null); }, Math.max(1, timeoutMs));
    proc.on('error', () => { clearTimeout(timer); resolve(null); });
    proc.on('exit', (code) => { clearTimeout(timer); resolve(code); });
  });
}

export interface VideoCaptureDeps {
  spawnFn?: Spawn;
  post?: PartPoster;
  dir?: string;
  display?: string;
  partBytes?: number;
  lateAudioWaitMs?: number;
  env?: NodeJS.ProcessEnv;
  now?: () => number;
  /** Register a callback for the bot's termination signal. Default: SIGTERM, only when the bot has
   *  installed its own SIGTERM handling (so this listener never changes what a signal does). */
  onTerminate?: (callback: () => void) => () => void;
}

function defaultOnTerminate(callback: () => void): () => void {
  if (process.listenerCount('SIGTERM') === 0) return () => {};
  process.on('SIGTERM', callback);
  return () => { process.off('SIGTERM', callback); };
}

/** The capture for this bot run, or null when video isn't wanted. */
export function createVideoCapture(inv: VideoInvocation, log: Log, deps: VideoCaptureDeps = {}): VideoCapture | null {
  const env = deps.env ?? process.env;
  if (!wantsVideo(inv, env)) return null;
  const now = deps.now ?? (() => Date.now());
  const sessionUid = inv.connectionId ?? 'session';
  const safe = sessionUid.replace(/[^\w.-]/g, '_');
  const dir = deps.dir ?? '/tmp';
  const files = {
    video: path.join(dir, `dialo-video-${safe}.webm`),
    audio: path.join(dir, `dialo-audio-${safe}.webm`),
    final: path.join(dir, `dialo-meeting-${safe}.webm`),
  };
  const spawnFn: Spawn = deps.spawnFn ?? ((cmd, args) => spawn(cmd, args, { stdio: ['ignore', 'ignore', 'pipe'] }));
  const post = deps.post ?? (inv.recordingUploadUrl
    ? httpPoster(inv.recordingUploadUrl, inv.internalSecret ?? '', sessionUid, inv.meeting_id ?? 0)
    : null);
  let ffmpeg: ChildProcess | null = null;
  let capturing = false;               // ffmpeg is up: only then is the audio worth keeping
  let startedAt = 0;
  let audioBytes = 0;
  let signalAt: number | null = null;
  let stoppedAt: number | null = null;
  let finishing: Promise<void> | null = null;
  let releaseSignal: () => void = () => {};

  const deadline = () => finishDeadline(stoppedAt ?? now(), signalAt, env);
  const left = () => deadline() - now();
  const cleanup = () => { for (const file of Object.values(files)) fs.rmSync(file, { force: true }); };

  const giveUp = (why: string) => {      // ffmpeg isn't running: stop teeing and drop the audio copy
    log(`video: ${why}`);
    capturing = false;
    ffmpeg = null;
    fs.rmSync(files.audio, { force: true });
  };

  const stopFfmpeg = (proc: ChildProcess): Promise<void> => new Promise((resolve) => {
    if (proc.exitCode !== null) { resolve(); return; }
    const timer = setTimeout(() => { proc.kill('SIGKILL'); resolve(); }, Math.max(1, Math.min(STOP_WAIT_MS, left())));
    proc.once('exit', () => { clearTimeout(timer); resolve(); });
    proc.kill('SIGINT');                 // ffmpeg finalises the file on SIGINT
  });

  const postWithRetry = async (sender: PartPoster, part: VideoPart): Promise<boolean> => {
    for (let attempt = 1; attempt <= 3 && left() > 0; attempt++) {
      try { await sender(part, Math.min(UPLOAD_TIMEOUT_MS, left())); return true; }
      catch (e) { log(`video: part ${part.seq} upload attempt ${attempt} failed: ${String(e)}`); }
    }
    return false;
  };

  const upload = async (file: string, seconds: number): Promise<void> => {
    if (!post) { log('video: no upload URL — the video stays unsent'); return; }
    const size = fs.statSync(file).size;
    const fd = fs.openSync(file, 'r');
    try {
      for (const range of partRanges(size, deps.partBytes)) {
        if (left() <= 0) { log(`video: out of time before part ${range.seq}; the video stays incomplete (audio is unaffected)`); return; }
        const bytes = Buffer.alloc(range.end - range.start);
        fs.readSync(fd, bytes, 0, bytes.length, range.start);
        const ok = await postWithRetry(post, { seq: range.seq, isFinal: range.isFinal, bytes, durationSeconds: seconds });
        if (!ok) { log(`video: giving up at part ${range.seq}; the video stays incomplete (audio is unaffected)`); return; }
      }
      log(`video: uploaded ${size} bytes (${seconds.toFixed(0)} s)`);
    } finally { fs.closeSync(fd); }
  };

  const finish = async (proc: ChildProcess): Promise<void> => {
    try {
      await new Promise((r) => setTimeout(r, Math.max(0, Math.min(deps.lateAudioWaitMs ?? LATE_AUDIO_WAIT_MS, left()))));
      await stopFfmpeg(proc);
      if (!fs.existsSync(files.video) || fs.statSync(files.video).size === 0) { log('video: nothing was captured'); return; }
      const seconds = (now() - startedAt) / 1000;
      const audio = audioBytes > 0 ? files.audio : null;
      const code = left() > 0 ? await run(spawnFn, muxArgs(files.video, audio, files.final), left()) : null;
      const ready = code === 0 && fs.existsSync(files.final) ? files.final : files.video;
      if (ready === files.video) log(`video: mux ${code === null ? 'ran out of time' : `failed (code ${code})`}; uploading the picture without sound`);
      await upload(ready, seconds);
    } catch (e) {
      log(`video: finishing failed: ${String(e)}`);
    } finally {
      cleanup();
      releaseSignal();
    }
  };

  return {
    audio(bytes) {
      if (!capturing || stoppedAt !== null || bytes.length === 0) return;
      try { fs.appendFileSync(files.audio, bytes); audioBytes += bytes.length; }
      catch (e) { log(`video: audio tee failed: ${String(e)}`); }
    },
    start() {
      if (ffmpeg || stoppedAt !== null) return;
      try {
        const proc = spawnFn('ffmpeg', captureArgs(deps.display ?? env.DISPLAY ?? ':99', files.video));
        ffmpeg = proc;
        capturing = true;
        startedAt = now();
        proc.on('error', (e) => giveUp(`ffmpeg could not start: ${String(e)}`));
        proc.on('exit', (code) => { if (stoppedAt === null) giveUp(`ffmpeg stopped early (code ${code})`); });
        proc.stderr?.on('data', (d: Buffer) => log(`video: ffmpeg: ${d.toString().trim().slice(0, 300)}`));
        releaseSignal = (deps.onTerminate ?? defaultOnTerminate)(() => { signalAt = signalAt ?? now(); });
        log('video: capturing the meeting display');
      } catch (e) { giveUp(`ffmpeg could not start: ${String(e)}`); }
    },
    stop() {
      if (stoppedAt !== null) return;
      stoppedAt = now();
      const proc = ffmpeg;
      if (!proc || !capturing) { releaseSignal(); cleanup(); return; }
      finishing = finish(proc);
    },
    settled() {
      if (!finishing) return Promise.resolve();
      const work = finishing;
      // A hard stop at the deadline even if a step misbehaves: the bot must exit on time.
      return new Promise<void>((resolve) => {
        const timer = setTimeout(resolve, Math.max(0, left()) + 500);
        void work.finally(() => { clearTimeout(timer); resolve(); });
      });
    },
  };
}

/** The audio sink, delegating every call, with each chunk also teed into the video capture. */
export function teeRecordingSink(sink: BotRecordingSink, capture: VideoCapture | null): BotRecordingSink {
  if (!capture) return sink;
  return {
    chunk: (key, seq, isFinal, format, bytes) => {
      const result = sink.chunk(key, seq, isFinal, format, bytes);
      capture.audio(bytes);
      return result;
    },
    close: (key) => sink.close(key),
  };
}

/** Start video with the audio recording. When the audio stops, video finishing starts in the
 *  background: nothing here waits for it (the bot awaits capture.settled() at the end of teardown). */
export function withVideoRecording(
  startRecording: () => Promise<() => Promise<void>>, capture: VideoCapture | null,
): () => Promise<() => Promise<void>> {
  if (!capture) return startRecording;
  return async () => {
    capture.start();
    let stopAudio: () => Promise<void>;
    try { stopAudio = await startRecording(); }
    catch (e) { capture.stop(); throw e; }
    return async () => {
      try { await stopAudio(); }
      finally { capture.stop(); }
    };
  };
}
