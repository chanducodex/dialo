// Copies Basecoat's scripts for the components Dialo uses (runtime, Select, Dropdown Menu, Popover) into
// src/dialo_intel/static/vendor/basecoat/js, unchanged. static/components.js turns Dialo's markup into theirs.
import { copyFileSync, mkdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const source = join(here, "node_modules", "basecoat-css", "dist", "js");
const target = join(here, "..", "src", "dialo_intel", "static", "vendor", "basecoat", "js");
const version = JSON.parse(readFileSync(join(here, "node_modules", "basecoat-css", "package.json"), "utf8")).version;
mkdirSync(target, { recursive: true });
for (const name of ["basecoat.min.js", "select.min.js", "dropdown-menu.min.js", "popover.min.js"]) {
  copyFileSync(join(source, name), join(target, name));
}
console.log(`vendor/basecoat/js: 4 scripts from basecoat-css ${version}`);
