# Bundled PDF.js assets (offline)

- Library: [PDF.js](https://mozilla.github.io/pdf.js/) (`pdfjs-dist`) **4.10.38**
- Source: npm package tarball `https://registry.npmjs.org/pdfjs-dist/-/pdfjs-dist-4.10.38.tgz`
- License: Apache License 2.0 (see `LICENSE` in this directory; cmaps/fonts keep their own license files)
- Files copied unmodified from the npm tarball:
  - `pdf.min.mjs` (`build/pdf.min.mjs`) — main PDF.js module
  - `pdf.worker.min.mjs` (`build/pdf.worker.min.mjs`) — worker module
  - `standard_fonts/` — standard font data for offline rendering
  - `cmaps/` — character maps for offline CJK/legacy encodings

The reader page loads these files from `/reader/static/pdfjs/...` (same origin).
No CDN or network access is required. `reader.js` uses PDF.js to render pages
into a `<canvas>` and an accessible text layer for selection.
