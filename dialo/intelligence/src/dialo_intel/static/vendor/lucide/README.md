# Lucide 1.88.0 (ISC)

Dialo's icons are [Lucide](https://lucide.dev), the set shadcn/ui uses, from `lucide-static` 1.88.0. Licence: ISC
(some icons come from Feather, MIT), in `LICENSE` next to this file.

- The paths Dialo uses are copied into `templates/_icons.html`, the `icon("name")` macro every page calls. It is made
  by `ui/icons.mjs`; change the table there and run `cd ui && npm run build:icons`.
- A few are drawn by the styles themselves as masks (select chevron, checkbox tick, spinner, alert icons) in
  `ui/dialo-ui.css`.
