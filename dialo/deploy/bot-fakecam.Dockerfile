# Local fix: give the bot's Chromium a fake camera so Teams' combined mic+camera permission
# check succeeds; without it Teams joins with audio OFF and the bot hears only silence.
FROM vexaai/vexa-bot:v0.12.29
RUN f=/app/core/meetings/modules/join/dist/browser-args.js \
 && grep -q '"--use-file-for-fake-video-capture=/dev/null",' "$f" \
 && sed -i 's#"--use-file-for-fake-video-capture=/dev/null",#"--use-fake-device-for-media-stream",#' "$f" \
 && grep -n 'use-fake-device-for-media-stream' "$f"
# Turn Teams live captions ON in the bot's own session, so its caption reader records
# speaker-named caption lines (tape: /tmp/captured-signal/*.jsonl, type "caption").
ENV VEXA_TEAMS_ENABLE_CAPTIONS=1
