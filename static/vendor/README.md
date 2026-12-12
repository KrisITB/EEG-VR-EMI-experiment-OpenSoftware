# Vendored third-party runtime files

The frozen system loads **nothing** from the internet at run time. Every file below is committed to
the repo and served by the app's own static mount (`main.py`, `app.mount("/", StaticFiles(...))`),
so `static/vendor/X` is reachable at `/vendor/X`. Guard tests: `tests/test_offline_runtime_guard.py`
(file hashes recorded here, no internet URL in a loading position) and
`tests/e2e/offline_pages.spec.js` (every page loaded with all non-localhost requests aborted).

Do not edit these files. To change one, replace it, update its hash here, and re-run the guard tests.

| File | Version | sha256 | Source |
|---|---|---|---|
| `aframe-1.4.2.min.js` | A-Frame 1.4.2 | `86cb0642dc14a4f554a436d4ef8377b8f4cd8090b1542b88b706767e8195eb11` | npm `aframe@1.4.2`, `dist/aframe.min.js`. **Byte-identical** to the previous CDN file `https://aframe.io/releases/1.4.2/aframe.min.js` (verified 2026-10-16). The package's other copy, `dist/aframe-v1.4.2.min.js` (sha256 `7c31db6d32d2d16c5c9be7d7726ae67c03887d560701a9fa937a3a5c6bcae6db`), differs only in the last-line `sourceMappingURL` comment (7 bytes) and was not used. |
| `smoothie-1.36.1.js` | SmoothieCharts 1.36.1 | `975a1ff731a0a6ad3df9f27d2ed9839bfeaa885cff67d515a0ab79e7045ba4b7` | npm `smoothie@1.36.1`, `smoothie.js` (no longer an npm dependency; this vendored copy is the only one). Served at `/vendor/smoothie-1.36.1.js` (unchanged URL). |
| `fonts/Roboto-msdf.json` | A-Frame default MSDF font | `217b4e06b3a9caf5d07c72deb8aeefd95e99176467b2a06199c3b7dee319be04` | `https://cdn.aframe.io/fonts/Roboto-msdf.json` (downloaded 2026-10-16). Used by every `<a-text>` via `font="/vendor/fonts/Roboto-msdf.json"`. |
| `fonts/Roboto-msdf.png` | same | `b738616df3178050bb52f980b7ecebd15b91f2269612812408103498eb862ebd` | `https://cdn.aframe.io/fonts/Roboto-msdf.png` (the atlas page named inside the `.json`). Roboto is Apache-2.0: `fonts/Roboto-LICENSE-Apache-2.0.txt`. |
| `fonts/Inter-latin-variable.woff2` | Inter v20, latin subset, variable weight | `3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62` | Google Fonts file `fonts.gstatic.com/s/inter/v20/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa1ZL7.woff2` (downloaded 2026-10-16). SIL OFL 1.1: `fonts/Inter-OFL.txt`. |
| `fonts/JetBrainsMono-latin-variable.woff2` | JetBrains Mono v24, latin subset, variable weight | `83c005d49d8a6a50474c73a5a36ac0468076e9c4a29da7bdb14995d80560a5be` | Google Fonts file `fonts.gstatic.com/s/jetbrainsmono/v24/tDbv2o-flEEny0FZhsfKu5WU4zr3E_BX0PnT8RD8yKwBNntkaToggR7BYRbKPxDcwg.woff2` (downloaded 2026-10-16). SIL OFL 1.1: `fonts/JetBrainsMono-OFL.txt`. |
| `fonts/fonts.css` | project file | (ours) | The one `@font-face` stylesheet for Inter and JetBrains Mono. Local files only; the pages' CSS font stacks keep their system-font fallback for a missing file. |

Weights used by the pages: Inter 300/400/500/600/700, JetBrains Mono 400/500/700 -- all covered by
the two variable files. Only the latin subset is shipped (the pages are English).

## What A-Frame could still try to fetch (not used by `vr.html`)

The A-Frame 1.4.2 bundle contains URLs for features this scene does not use: controller/hand models
(`cdn.aframe.io/controllers/...`, only if a controller component is added to the scene), the Draco
decoder (`gstatic.com/draco`, only for compressed glTF), the WebVR polyfill device database
(`dpdb.webvr.rocks`), and the inspector (`unpkg.com/aframe-inspector`, only on the inspector key
shortcut). If a controller, glTF or `text` with the default font is added to `vr.html`, it must point
at a local file, and the offline Playwright spec will show any attempt.
