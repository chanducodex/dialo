# The Chrome for Testing notetaker plus Dialo page scripts, appended to the page bundle the bot injects into every frame
# at document start (BROWSER_UTILS_PATH, /app/browser-utils.global.js):
#   teams-codec-guard.js   keeps Teams on Opus audio (its WASM codec worklet fails in the notetaker browser)
#   self-view-unmirror.js  shows the notetaker camera tile the right way round in the video recording
ARG BASE
FROM ${BASE}
USER root
COPY teams-codec-guard.js self-view-unmirror.js /tmp/dialo-page/
RUN for f in /app/browser-utils.global.js /app/core/meetings/services/bot/dist/browser-utils.global.js; do \
      if [ -f "$f" ]; then cat /tmp/dialo-page/teams-codec-guard.js /tmp/dialo-page/self-view-unmirror.js >> "$f" \
        && node --check "$f" && grep -c "__dialoTeamsCodecGuard\|__dialoSelfViewUnmirror" "$f"; fi; \
    done && rm -rf /tmp/dialo-page
