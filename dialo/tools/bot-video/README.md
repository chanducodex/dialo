# Bot with meeting video recording

The engine's bot records the meeting's audio only. This kit layers video on an audio-only bot image:

- **ffmpeg, LGPL-2.1-or-later only.** It is built from the official FFmpeg 7.1.1 source. The SHA-256 is
  pinned after checking the release signature with the FFmpeg release signing key (fingerprint
  `FCF9 86EA 15E6 E293 A564 4F10 B432 2F04 D676 58D8`).
  - Configured with `--disable-gpl --disable-nonfree --disable-autodetect --disable-everything`. Only
    x11grab (libxcb, MIT), the libvpx VP9 encoder (BSD-3-Clause) and the libopus encoder (BSD-3-Clause)
    are enabled, plus WebM/Matroska.
  - Installed in `/opt/dialo-ffmpeg`, with the licence and a source note in `share/licenses/`.
  - The build fails if the result is not LGPL.
- **`video-capture.js`**, compiled from `video-capture.ts`. It:
  1. captures the bot's virtual display at 1280x720 and 8 fps;
  2. tees the audio recording's own chunks;
  3. muxes them in with a stream copy;
  4. uploads the result as the recording's `video` media file.
- **A guarded patch to the compiled `dist/index.js`.** Video starts with the audio recording. When that
  stops, video finishing starts in the background. The bot waits for it only at the very end, after
  the audio, transcript and terminal lifecycle event are final.

```
docker build -t vexaai/vexa-bot:v0.12.29-dialo-video-lgpl .
```

Then set `BROWSER_IMAGE=vexaai/vexa-bot:v0.12.29-dialo-video-lgpl` in `deploy/compose/.env` and recreate the
runtime. Alternatively, retag the image under the tag the runtime already uses.

**Time budget.** Finishing (stop ffmpeg, mux, upload) has a deadline:
- 120 s for a graceful end (`VEXA_VIDEO_FINISH_BUDGET_MS`);
- after a SIGTERM, the bot's own force-exit window (`BOT_SIGTERM_GRACE_MS`, 20 s) minus 4 s.

ffmpeg and the mux are killed at the deadline, and uploads time out. An upload that runs out of time
is never marked final, so Dialo keeps playing the complete audio.

**Turning it off:** set `VEXA_VIDEO_RECORDING=0` in the bot's environment. The bot also skips video when
an invocation's `captureModes` leaves out `video`.

**Tests:** `npx tsx video-capture.test.ts`, run inside the bot image.

**Cost:** while capturing, ffmpeg uses 10 to 40% of one core. A mostly still meeting view is under
1 MB a minute; busy video tiles can reach about 7 MB a minute.

**Licensing note:** the upstream base bot image already ships Debian's `libavcodec60` with GPL
`libx264`, `libx265` and `libpostproc`. They are pulled in by `gstreamer1.0-libav` and
`libasound2-plugins`. This kit adds none of them, and its ffmpeg does not link them.
