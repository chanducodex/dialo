/**
 * L3 — meeting video capture (video-capture.ts). OFFLINE: ffmpeg is a fake process and the upload is
 * an injected poster, so this proves the wiring, the ffmpeg arguments, the audio tee, the mux step, the
 * byte-exact part upload and the finishing deadline without a display or a server. The live x11grab
 * path is proven by the image smoke test (ffmpeg against a real Xvfb), the full meeting only by a live run.
 * Run: npx tsx src/video-capture.test.ts
 */
import { EventEmitter } from 'node:events';
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import {
  captureArgs, createVideoCapture, finishDeadline, muxArgs, partBody, partRanges, teeRecordingSink, wantsVideo,
  withVideoRecording, type VideoCapture, type VideoPart,
} from './video-capture.js';
import type { BotRecordingSink } from './recording.js';

let failed = 0;
const check = (name: string, cond: boolean, detail = '') => {
  console.log(`  ${cond ? 'ok  ' : 'FAIL'} ${name}${cond ? '' : '  -- ' + detail}`);
  if (!cond) failed++;
};

const VIDEO_BYTES = Buffer.from('VIDEO-'.repeat(50));
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

type FakeProc = EventEmitter & { kill: (s?: string) => boolean; exitCode: number | null; stderr: EventEmitter; signals: string[] };

/** A fake ffmpeg. The capture run writes the video at once and exits when signalled; the mux run writes
 *  video+audio and exits (or hangs until killed, or fails); `startError` makes the capture spawn fail. */
function fakeFfmpeg(opts: { muxCode?: number; muxHangs?: boolean; startError?: boolean } = {}) {
  const calls: string[][] = [];
  const procs: FakeProc[] = [];
  const spawnFn = (_cmd: string, args: string[]) => {
    calls.push(args);
    const proc = new EventEmitter() as FakeProc;
    proc.exitCode = null;
    proc.stderr = new EventEmitter();
    proc.signals = [];
    const exit = (code: number | null) => { if (proc.exitCode === null) { proc.exitCode = code ?? 1; proc.emit('exit', code); } };
    proc.kill = (signal?: string) => { proc.signals.push(signal ?? 'SIGTERM'); setImmediate(() => exit(signal === 'SIGKILL' ? null : 0)); return true; };
    procs.push(proc);
    const out = args[args.length - 1];
    if (args.includes('x11grab')) {
      if (opts.startError) setImmediate(() => proc.emit('error', new Error('spawn ffmpeg ENOENT')));
      else fs.writeFileSync(out, VIDEO_BYTES);
    } else if (!opts.muxHangs) {
      const inputs = args.flatMap((a, i) => (args[i - 1] === '-i' ? [a] : []));
      const code = opts.muxCode ?? 0;
      if (code === 0) fs.writeFileSync(out, Buffer.concat(inputs.map((f) => fs.readFileSync(f))));
      setImmediate(() => exit(code));
    }
    return proc as never;
  };
  return { calls, procs, spawnFn };
}

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'dialo-video-test-'));
const inv = { recordingEnabled: true, captureModes: ['audio', 'video'], connectionId: 'conn/1', meeting_id: 7 };
const quiet = { lateAudioWaitMs: 0, onTerminate: () => () => {} };

async function run(cap: VideoCapture): Promise<number> {
  const t0 = Date.now();
  cap.stop();
  await cap.settled();
  return Date.now() - t0;
}

async function main() {
  console.log('video-capture');

  check('on when recording with video in captureModes', wantsVideo(inv, {}));
  check('on when captureModes is absent', wantsVideo({ recordingEnabled: true }, {}));
  check('off without recording', !wantsVideo({ ...inv, recordingEnabled: false }, {}));
  check('off when captureModes leaves video out', !wantsVideo({ ...inv, captureModes: ['audio'] }, {}));
  check('off with VEXA_VIDEO_RECORDING=0', !wantsVideo(inv, { VEXA_VIDEO_RECORDING: '0' }));
  check('no capture object when off', createVideoCapture({ ...inv, recordingEnabled: false }, () => {}) === null);

  const args = captureArgs(':99', '/tmp/v.webm');
  check('captures the display with x11grab', args.join(' ').includes('-f x11grab') && args.includes(':99'));
  check('encodes VP9 WebM, scaled to 1280 wide, without audio',
        args.includes('libvpx-vp9') && args.includes('scale=1280:-2') && args.includes('-an') && args.at(-1) === '/tmp/v.webm');
  check('mux copies streams and maps the audio', muxArgs('v', 'a', 'o').join(' ') === '-y -loglevel error -i v -i a -map 0:v:0 -map 1:a:0 -c copy o');
  check('mux without audio still remuxes the video', muxArgs('v', null, 'o').join(' ') === '-y -loglevel error -i v -map 0:v:0 -c copy o');

  const ranges = partRanges(20, 8);
  check('parts cover the file in order and only the last is final',
        JSON.stringify(ranges) === JSON.stringify([{ seq: 0, start: 0, end: 8, isFinal: false },
          { seq: 1, start: 8, end: 16, isFinal: false }, { seq: 2, start: 16, end: 20, isFinal: true }]));
  check('an empty file is one final part', partRanges(0, 8).length === 1 && partRanges(0, 8)[0].isFinal);

  const { body } = partBody('conn-1', 7, { seq: 3, isFinal: true, bytes: Buffer.from('xyz'), durationSeconds: 12 });
  const text = body.toString();
  check('each part says media_type video, its seq and finality',
        text.includes('name="media_type"\r\n\r\nvideo') && text.includes('name="chunk_seq"\r\n\r\n3')
        && text.includes('name="is_final"\r\n\r\ntrue') && text.includes('"session_uid":"conn-1"') && text.includes('xyz'));

  // ── the finishing deadline ──
  check('a graceful end gets the default 120 s budget', finishDeadline(1_000, null, {}) === 121_000);
  check('the budget can be set', finishDeadline(1_000, null, { VEXA_VIDEO_FINISH_BUDGET_MS: '5000' }) === 6_000);
  check('a SIGTERM cuts it to the 20 s force-exit window minus a margin', finishDeadline(1_000, 2_000, {}) === 18_000);
  check('the SIGTERM window follows BOT_SIGTERM_GRACE_MS', finishDeadline(1_000, 2_000, { BOT_SIGTERM_GRACE_MS: '10000' }) === 8_000);
  check('a SIGTERM never extends a shorter budget',
        finishDeadline(1_000, 2_000, { VEXA_VIDEO_FINISH_BUDGET_MS: '3000' }) === 4_000);

  // ── the whole run: start, audio tee, stop, mux, byte-exact upload ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg();
    const parts: VideoPart[] = [];
    const cap = createVideoCapture(inv, () => {}, {
      ...quiet, dir, spawnFn: ff.spawnFn, post: async (p) => { parts.push(p); }, partBytes: 100, env: {},
    })!;
    cap.start();
    cap.audio(Buffer.from('AUDIO1'));
    cap.audio(Buffer.from('AUDIO2'));
    await run(cap);
    const sent = Buffer.concat(parts.map((p) => p.bytes));
    check('the uploaded parts join back into the muxed file', sent.equals(Buffer.concat([VIDEO_BYTES, Buffer.from('AUDIO1AUDIO2')])),
          `${sent.length} bytes`);
    check('parts are numbered in order and the last is final',
          parts.map((p) => p.seq).join() === '0,1,2,3' && parts.filter((p) => p.isFinal).length === 1 && parts.at(-1)!.isFinal);
    check('ffmpeg is asked to finalise with SIGINT', ff.procs[0].signals[0] === 'SIGINT');
    check('the mux used the teed audio', ff.calls[1]?.includes(path.join(dir, 'dialo-audio-conn_1.webm')) === true);
    check('local files are removed afterwards', fs.readdirSync(dir).length === 0, fs.readdirSync(dir).join());
    cap.stop();
    await cap.settled();
    check('finishing runs once', parts.length === 4);
  }

  // ── stop() returns at once: the bot's teardown never waits for video ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg();
    let release: () => void = () => {};
    const gate = new Promise<void>((r) => { release = r; });
    const cap = createVideoCapture(inv, () => {}, {
      ...quiet, dir, spawnFn: ff.spawnFn, post: async () => { await gate; }, env: {},
    })!;
    cap.start();
    const t0 = Date.now();
    cap.stop();
    check('stop() returns without waiting for the upload', Date.now() - t0 < 50);
    let settled = false;
    const waiting = cap.settled().then(() => { settled = true; });
    await sleep(50);
    check('settled() waits for the upload to finish', !settled);
    release();
    await waiting;
    check('settled() resolves once it has', settled);
  }

  // ── a mux that hangs is killed at the deadline; nothing incomplete is marked final ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg({ muxHangs: true });
    const parts: VideoPart[] = [];
    const logs: string[] = [];
    const cap = createVideoCapture(inv, (m) => logs.push(m), {
      ...quiet, dir, spawnFn: ff.spawnFn, post: async (p) => { parts.push(p); }, env: { VEXA_VIDEO_FINISH_BUDGET_MS: '300' },
    })!;
    cap.start();
    const took = await run(cap);
    check('a hanging mux is killed', ff.procs[1]?.signals.includes('SIGKILL') === true);
    check('finishing ends near its deadline', took < 1_500, `${took} ms`);
    check('nothing is uploaded once time is up', parts.length === 0 && logs.some((l) => l.includes('out of time')));
  }

  // ── uploads that keep failing stop at the deadline and never send a final part ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg();
    const parts: VideoPart[] = [];
    const cap = createVideoCapture(inv, () => {}, {
      ...quiet, dir, spawnFn: ff.spawnFn, partBytes: 100, env: { VEXA_VIDEO_FINISH_BUDGET_MS: '400' },
      post: async (p, timeoutMs) => {
        if (p.seq === 0) { parts.push(p); return; }
        await sleep(timeoutMs);
        throw new Error('upload timed out');
      },
    })!;
    cap.start();
    const took = await run(cap);
    check('a stuck upload is cut off at the deadline', took < 1_500, `${took} ms`);
    check('the parts that made it stay, and none is final', parts.length === 1 && !parts.some((p) => p.isFinal));
  }

  // ── a SIGTERM during finishing shrinks the budget to the force-exit window ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg({ muxHangs: true });
    let terminate: () => void = () => {};
    const cap = createVideoCapture(inv, () => {}, {
      dir, spawnFn: ff.spawnFn, post: async () => {}, lateAudioWaitMs: 0,
      env: { BOT_SIGTERM_GRACE_MS: '4300' },                 // 4.3 s window minus the 4 s margin = 0.3 s
      onTerminate: (cb) => { terminate = cb; return () => {}; },
    })!;
    cap.start();
    terminate();
    const took = await run(cap);
    check('after a SIGTERM, finishing gives up inside the window', took < 1_500, `${took} ms`);
  }

  // ── an upload that keeps failing is retried, then given up, and never throws ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg();
    let tries = 0;
    const logs: string[] = [];
    const cap = createVideoCapture(inv, (m) => logs.push(m), {
      ...quiet, dir, spawnFn: ff.spawnFn, post: async () => { tries++; throw new Error('503'); }, env: {},
    })!;
    cap.start();
    let threw = false;
    try { await run(cap); } catch { threw = true; }
    check('three tries, then give up without throwing', tries === 3 && !threw && logs.some((l) => l.includes('giving up')));
  }

  // ── mux failure still sends the picture ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg({ muxCode: 1 });
    const parts: VideoPart[] = [];
    const cap = createVideoCapture(inv, () => {}, {
      ...quiet, dir, spawnFn: ff.spawnFn, post: async (p) => { parts.push(p); }, env: {},
    })!;
    cap.start();
    cap.audio(Buffer.from('A'));
    await run(cap);
    check('a failed mux uploads the video alone', Buffer.concat(parts.map((p) => p.bytes)).equals(VIDEO_BYTES));
  }

  // ── ffmpeg that can't start: stop teeing and drop the audio copy ──
  {
    const dir = tmp();
    const ff = fakeFfmpeg({ startError: true });
    const parts: VideoPart[] = [];
    const logs: string[] = [];
    const cap = createVideoCapture(inv, (m) => logs.push(m), {
      ...quiet, dir, spawnFn: ff.spawnFn, post: async (p) => { parts.push(p); }, env: {},
    })!;
    cap.start();
    cap.audio(Buffer.from('BEFORE'));
    await sleep(10);                                        // the spawn error arrives asynchronously
    cap.audio(Buffer.from('AFTER'));
    check('the audio copy is deleted when ffmpeg fails', !fs.existsSync(path.join(dir, 'dialo-audio-conn_1.webm')));
    await run(cap);
    check('nothing is uploaded and the failure is logged',
          parts.length === 0 && logs.some((l) => l.includes('could not start')) && fs.readdirSync(dir).length === 0);
  }

  // ── wiring helpers ──
  {
    class PrototypeSink {
      seen: string[] = [];
      chunk(_k: string, seq: number) { this.seen.push(`sink${seq}`); return `ack${seq}` as unknown as void; }
      close(_k: string) { this.seen.push('close'); }
    }
    const sink = new PrototypeSink();
    const teed: Buffer[] = [];
    const capture: VideoCapture = { audio: (b) => { teed.push(Buffer.from(b)); }, start: () => {}, stop: () => {}, settled: async () => {} };
    const tee = teeRecordingSink(sink as unknown as BotRecordingSink, capture);
    const result = tee.chunk('k', 0, false, 'webm', Buffer.from('ab')) as unknown as string;
    tee.close('k');
    check('the tee forwards chunk and close to a sink whose methods are on its prototype', sink.seen.join() === 'sink0,close');
    check("the tee returns the sink's own result", result === 'ack0');
    check('the tee copies chunk bytes to the video capture', teed.length === 1 && teed[0].toString() === 'ab');
    check('no capture leaves the sink untouched', teeRecordingSink(sink as unknown as BotRecordingSink, null) === (sink as unknown));
  }
  {
    const order: string[] = [];
    const capture: VideoCapture = {
      audio: () => {}, start: () => { order.push('video-start'); }, stop: () => { order.push('video-stop'); }, settled: async () => {},
    };
    const start = withVideoRecording(async () => { order.push('audio-start'); return async () => { order.push('audio-stop'); }; }, capture);
    const stop = await start();
    await stop();
    check('video starts with the audio and is stopped after it', order.join() === 'video-start,audio-start,audio-stop,video-stop');
    const failing = withVideoRecording(async () => { throw new Error('page gone'); }, capture);
    let threw = false;
    try { await failing(); } catch { threw = true; }
    check('a failed audio start still stops the video and rethrows', threw && order.at(-1) === 'video-stop');
  }

  console.log(failed ? `\nFAIL: ${failed} check(s) failed` : '\nall video-capture checks passed');
  process.exit(failed ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(1); });
