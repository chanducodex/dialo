
/* Dialo: show the notetaker's own camera tile the right way round. Meeting apps mirror your own video, as a mirror
   would; the video recording is the meeting as the notetaker sees it, so its card came out backwards there. Other
   people always see it the right way round. Remote video and screen shares are never mirrored, so un-mirroring any
   mirrored element that holds a video or canvas changes only the notetaker's own tile. */
(() => {
  if (window.__dialoSelfViewUnmirror) return;
  window.__dialoSelfViewUnmirror = true;
  const MAX_UP = 6;
  let told = false;
  const numbers = (t) => t.slice(t.indexOf('(') + 1, t.lastIndexOf(')')).split(',').map(Number);
  const unmirrored = (t) => {
    if (!t || t === 'none') return null;
    if (t.startsWith('matrix(')) {
      const m = numbers(t);
      if (m.length !== 6 || !(m[0] < 0) || !(m[3] > 0)) return null;           // scaleX(-1), keep any translation
      return 'matrix(' + [-m[0], m[1], -m[2], m[3], m[4], m[5]].join(', ') + ')';
    }
    if (t.startsWith('matrix3d(')) {
      const m = numbers(t);
      if (m.length !== 16 || !(m[0] < 0) || !(m[5] > 0)) return null;           // rotateY(180deg) / scale3d(-1, 1, 1)
      const out = m.slice();
      out[0] = -m[0]; out[2] = -m[2]; out[8] = -m[8]; out[10] = Math.abs(m[10]);
      return 'matrix3d(' + out.join(', ') + ')';
    }
    return null;
  };
  const fix = () => {
    try {
      document.querySelectorAll('video, canvas').forEach((media) => {
        let el = media;
        for (let i = 0; el && el !== document.body && el !== document.documentElement && i < MAX_UP; i += 1) {
          const right = unmirrored(getComputedStyle(el).transform);
          if (right) {
            el.style.setProperty('transform', right, 'important');
            if (!told) {
              told = true;
              try { console.log('[dialo] self view: showing the notetaker\'s own tile the right way round'); } catch (e) {}
            }
          }
          el = el.parentElement;
        }
      });
    } catch (e) { /* never get in the meeting's way */ }
  };
  const start = () => { fix(); setInterval(fix, 2000); };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})();
