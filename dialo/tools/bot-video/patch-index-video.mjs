// Wire meeting video recording into the compiled bot (dist/index.js) of the v0.12.29 image.
// Each replacement must match exactly once, or the build fails: never patch a file we don't recognise.
import { readFileSync, writeFileSync } from 'node:fs';

const file = process.argv[2];
let src = readFileSync(file, 'utf8');

const swaps = [
  [
    "import { createBotRecordingSink } from './recording.js';",
    "import { createBotRecordingSink } from './recording.js';\n" +
    "import { createVideoCapture, teeRecordingSink, withVideoRecording } from './video-capture.js';",
  ],
  [
    "const recording = inv.recordingEnabled ? createBotRecordingSink({ inv, log: (m) => console.log(`[bot] ${m}`) }) : undefined;",
    "const videoCapture = createVideoCapture(inv, (m) => console.log(`[bot] ${m}`));\n" +
    "    const recording = inv.recordingEnabled ? teeRecordingSink(createBotRecordingSink({ inv, log: (m) => console.log(`[bot] ${m}`) }), videoCapture) : undefined;",
  ],
  [
    "startRecording: rec ? () => startRecording(sess.page, inv, rec) : undefined,",
    "startRecording: rec ? withVideoRecording(() => startRecording(sess.page, inv, rec), videoCapture) : undefined,",
  ],
  [
    // Last: the video finishes after the audio, transcript and terminal event are all final.
    "await uploadSignalTapes(signalRecorder, { inv });",
    "await uploadSignalTapes(signalRecorder, { inv });\n" +
    "        await videoCapture?.settled();",
  ],
];

for (const [from, to] of swaps) {
  const count = src.split(from).length - 1;
  if (count !== 1) {
    console.error(`patch-index: expected exactly one match, found ${count}: ${from.slice(0, 80)}`);
    process.exit(1);
  }
  src = src.replace(from, to);
}
writeFileSync(file, src);
console.log('patch-index: video recording wired into', file);
