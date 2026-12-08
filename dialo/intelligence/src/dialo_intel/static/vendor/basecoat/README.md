# Basecoat UI 1.4.3 (MIT)

Dialo's controls use the recipes of [Basecoat UI](https://basecoatui.com) 1.4.3, "vega" style: the shadcn/ui
components for plain HTML. Licence: MIT, in `LICENSE.md` next to this file.

- `basecoat-dialo.css` is built; don't edit it. Its source is `ui/dialo-ui.css`. Rebuild with
  `cd ui && npm ci && npm run build` (Tailwind CSS 4.3.5, MIT; every version is pinned in `ui/package-lock.json`).
- The recipes are applied to Dialo's own class names (`.btn .ghost .danger .small`, `.iconbtn`, `.pill`, `.banner`,
  `.card`, `.tabs`, `details.drop`, bare form fields), so pages needed few markup changes. Basecoat's attribute API
  (`data-variant`, `data-size`) works too. Basecoat's own stylesheet isn't loaded as-is: several of its class names
  (`.card .tabs .item .badge .bubble .empty .label .avatar`) mean something else in Dialo.
- Everything is in cascade layers, under Dialo's own unlayered stylesheets, so a page's rule always wins.
- `js/` holds Basecoat's own scripts for Select, Dropdown Menu and Popover (with its runtime), copied unchanged by
  `npm run build:js`. `static/components.js` turns Dialo's server-rendered `<select>`s and `<details class="drop">`
  menus into those components once scripts run; without scripts the plain HTML still works. The real `<select>`
  stays in the form and receives every change. `data-native` on a select or a menu keeps it as it is.
