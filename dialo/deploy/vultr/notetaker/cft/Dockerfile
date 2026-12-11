# The video notetaker on Google Chrome for Testing 141 (same version as Playwright's Chromium 1194, but with H.264).
# Playwright's Chromium has no H.264, and with a camera on, Teams then builds offers Chromium rejects
# ("BUNDLE group contains a codec collision for header extension id"), dropping the bot about 40 s in.
# Fix reported in https://github.com/aimable-ai/vexa/pull/44. Source zip: Google's chrome-for-testing-public bucket.
ARG BASE
FROM ${BASE}
USER root
COPY chrome-linux64.zip /tmp/chrome-linux64.zip
RUN cd /opt && python3 -c "import zipfile; zipfile.ZipFile('/tmp/chrome-linux64.zip').extractall('/opt/chrome-cft')" \
 && chmod -R a+rX /opt/chrome-cft && chmod a+x /opt/chrome-cft/chrome-linux64/chrome /opt/chrome-cft/chrome-linux64/chrome_crashpad_handler /opt/chrome-cft/chrome-linux64/chrome_sandbox 2>/dev/null; rm -f /tmp/chrome-linux64.zip \
 && (ldd /opt/chrome-cft/chrome-linux64/chrome | grep "not found" || true) \
 && /opt/chrome-cft/chrome-linux64/chrome --version \
 && f=/app/core/meetings/modules/remote-browser/dist/browser.js \
 && grep -q "headless: opts.headless ?? false," "$f" \
 && sed -i "s#headless: opts.headless ?? false,#headless: opts.headless ?? false, executablePath: process.env.DIALO_CHROME_PATH || undefined,#" "$f" \
 && grep -n "DIALO_CHROME_PATH" "$f"
ENV DIALO_CHROME_PATH=/opt/chrome-cft/chrome-linux64/chrome
