
/* Dialo: keep Teams on Opus audio. Teams can switch a call to its own SATIN/MUCH codecs, decoded by a WASM worklet
   in the page; in the notetaker's browser that worklet fails and every inbound audio track is silent. Teams reads
   the switch from its config (…audioWasmCodec.enable): this turns it off in every /config/vN/ response, so meeting
   audio arrives as Opus. Same approach as Vexa issue #2084 and attendee-labs/attendee PR #1208. */
(() => {
  if (window.__dialoTeamsCodecGuard || typeof window.fetch !== 'function') return;
  window.__dialoTeamsCodecGuard = true;
  const isConfig = (input) => {
    try {
      const raw = input instanceof Request ? input.url : String(input);
      return /^\/config\/v\d+\//i.test(new URL(raw, location.href).pathname);
    } catch (e) { return false; }
  };
  const disable = (v, depth) => {
    let n = 0;
    if (!v || typeof v !== 'object' || depth > 40) return n;
    for (const k of Object.keys(v)) {
      const c = v[k];
      if (!c || typeof c !== 'object') continue;
      if (k === 'audioWasmCodec' && c.enable && c.enable !== 'false') { c.enable = false; n++; }
      else n += disable(c, depth + 1);
    }
    return n;
  };
  const rewrite = async (res) => {
    try {
      if (!res || res.status !== 200) return res;
      const cfg = await res.clone().json();
      const n = disable(cfg, 0);
      if (!n) return res;
      try { console.log('[dialo] teams codec guard: turned off ' + n + ' custom audio codec setting(s)'); } catch (e) {}
      const out = new Response(JSON.stringify(cfg), { status: res.status, statusText: res.statusText, headers: res.headers });
      Object.defineProperty(out, 'url', { value: res.url });
      return out;
    } catch (e) { return res; }
  };
  const orig = window.fetch;
  window.fetch = function fetch(input) {
    const p = orig.apply(this, arguments);
    return isConfig(input) && p && typeof p.then === 'function' ? p.then(rewrite) : p;
  };
})();
