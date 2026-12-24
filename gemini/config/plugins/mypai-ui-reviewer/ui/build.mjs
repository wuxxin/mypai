import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const outHtml = resolve(here, "../assets/app.html");

const built = await Bun.build({
  entrypoints: [resolve(here, "app.ts")],
  target: "browser",
  format: "esm",
  minify: true,
  bundle: true,
});

if (!built.success) {
  for (const msg of built.logs) {
    console.error(msg);
  }
  process.exit(1);
}

const jsCode = await built.outputs[0].text();
const cssCode = readFileSync(resolve(here, "styles.css"), "utf-8");

const html = `<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>MyPAI UI Reviewer</title>
  <style>${cssCode}</style>
</head>
<body>
  <div id="app-shell" class="app-shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-badge">UI</span>
        <span class="brand-title">MyPAI UI Reviewer</span>
        <span id="open-count-pill" class="open-pill">0 open</span>
      </div>
      <div class="topbar-actions">
        <button id="btn-refresh" type="button" class="icon-btn" title="Refresh wish queue">↻</button>
        <button id="btn-open-browser" type="button" class="btn btn-primary">Open in Browser Pane ↗</button>
      </div>
    </header>

    <div class="target-bar">
      <div class="target-group">
        <span class="section-kicker">TARGET:</span>
        <div id="target-pills" class="target-group"></div>
      </div>
      <button id="btn-drop-png" type="button" class="btn">+ Drop / Paste PNG</button>
      <input id="png-file-input" type="file" accept="image/png" class="hidden" />
    </div>

    <main class="main-scroll">
      <section>
        <div class="section-head">
          <span id="queue-dir-label" class="section-kicker">WISH QUEUE (~/agent-shared/ui-feedback/)</span>
          <span id="selected-count-label" class="selected-count">0 selected</span>
        </div>
        <div id="wish-list" class="wish-list"></div>
      </section>

      <section class="panel">
        <div class="section-head">
          <span id="canvas-title" class="section-kicker">CANVAS</span>
          <div class="canvas-tools">
            <button id="tool-select" type="button" class="tool-btn">Select</button>
            <button id="tool-rect" type="button" class="tool-btn rect active">□ Rect</button>
            <button id="tool-arrow" type="button" class="tool-btn arrow">↗ Arrow</button>
            <button id="tool-clear" type="button" class="tool-btn">Clear</button>
          </div>
        </div>
        <div class="canvas-stage">
          <canvas id="annotator-canvas" class="hidden"></canvas>
          <div id="canvas-empty" class="empty-state">Select a wish to view or annotate.</div>
        </div>
        <div id="callout-list" class="callout-list"></div>
      </section>

      <section class="panel">
        <div class="section-head">
          <span class="section-kicker">NOTE &amp; METADATA</span>
          <span id="save-status" class="save-status">Saved · normalized 0..1 coords</span>
        </div>
        <input id="edit-title" type="text" class="field-input" placeholder="Wish title..." style="margin-bottom:6px" />
        <div class="meta-grid">
          <select id="edit-surface" class="field-select" title="Surface">
            <option value="webui">webui</option>
            <option value="router-ui">router-ui</option>
            <option value="gtk4">gtk4</option>
            <option value="tray">tray</option>
            <option value="desktop">desktop</option>
            <option value="other">other</option>
          </select>
          <input id="edit-route" type="text" class="field-input" placeholder="#/sessions" title="Route" />
          <select id="edit-theme" class="field-select" title="Theme">
            <option value="unknown">theme: auto</option>
            <option value="dark">dark</option>
            <option value="light">light</option>
          </select>
        </div>
        <textarea id="edit-note" class="field-textarea" placeholder="Add UI feedback details..."></textarea>
      </section>
    </main>

    <footer class="footer-bar">
      <div class="footer-row">
        <div class="footer-group">
          <button id="btn-attach-pills" type="button" class="btn btn-primary" disabled>Attach Context Pills (0)</button>
          <button id="btn-send-batch" type="button" class="btn btn-emerald" disabled>Send Batch to Chat</button>
        </div>
      </div>
      <div class="footer-row">
        <button id="btn-promote-board" type="button" class="btn" disabled>Create Board Idea (non_private)</button>
        <button id="btn-clear-resolved" type="button" class="btn btn-danger" disabled>Clear Resolved</button>
      </div>
      <div id="status-toast" class="status-toast"></div>
    </footer>
  </div>
  <script type="module">${jsCode.replace(/<\/script>/gi, "<\\/script>")}</script>
</body>
</html>
`;

mkdirSync(dirname(outHtml), { recursive: true });
writeFileSync(outHtml, html, "utf-8");
console.log(`Built ${outHtml} (${Buffer.byteLength(html, "utf-8")} bytes)`);
