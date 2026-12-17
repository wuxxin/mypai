#!/usr/bin/env bun
/**
 * Render a unified diff (`changes.patch` from file or stdin) into a single
 * 100% offline self-contained Diff2HtmlUI HTML bundle (`diff.html`) safe to
 * serve inside `<iframe sandbox="allow-scripts">` with strict CSP
 * (`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:;`).
 */

import { readFileSync, writeFileSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const NODE_MODULES = join(HERE, "node_modules");

function usage(): never {
    console.error("Usage: render-diff-html [--title TITLE] [--output FILE] [PATCH_FILE|-]");
    process.exit(2);
}

function escapeHtml(raw: string): string {
    return raw
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
}

function escapeInlineScript(raw: string): string {
    return raw.replace(/<\/script/gi, "<\\/script");
}

function escapeInlineStyle(raw: string): string {
    return raw.replace(/<\/style/gi, "<\\/style");
}

function readBundleAsset(relPath: string): string {
    const full = join(NODE_MODULES, relPath);
    if (!existsSync(full)) {
        throw new Error(`Missing diff-renderer asset: ${full} (run 'bun install' in tools/diff-renderer)`);
    }
    return readFileSync(full, "utf-8");
}

function parseArgs(argv: string[]): { inputPath: string; outputPath: string | null; title: string } {
    let inputPath = "-";
    let outputPath: string | null = null;
    let title = "Evidence Pack Diff";

    for (let i = 0; i < argv.length; i += 1) {
        const arg = argv[i];
        if (arg === "-h" || arg === "--help") {
            usage();
        } else if (arg === "-o" || arg === "--output") {
            if (i + 1 >= argv.length) usage();
            outputPath = argv[++i];
        } else if (arg === "--title") {
            if (i + 1 >= argv.length) usage();
            title = argv[++i];
        } else if (arg.startsWith("-")) {
            console.error(`Unknown option: ${arg}`);
            usage();
        } else {
            inputPath = arg;
        }
    }
    return { inputPath, outputPath, title };
}

async function readDiffInput(inputPath: string): Promise<string> {
    if (inputPath === "-") {
        return await Bun.stdin.text();
    }
    return readFileSync(inputPath, "utf-8");
}

function buildHtml(diffText: string, title: string): string {
    const diff2htmlCss = escapeInlineStyle(readBundleAsset("diff2html/bundles/css/diff2html.min.css"));
    const hljsLightCss = escapeInlineStyle(readBundleAsset("highlight.js/styles/github.min.css"));
    const hljsDarkCss = escapeInlineStyle(readBundleAsset("highlight.js/styles/github-dark.min.css"));
    const diff2htmlUiJs = escapeInlineScript(readBundleAsset("diff2html/bundles/js/diff2html-ui.min.js"));

    const safeTitle = escapeHtml(title);
    const diffJson = JSON.stringify(diffText).replace(/</g, "\\u003c").replace(/>/g, "\\u003e");
    const isEmpty = diffText.trim().length === 0;

    return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light dark" />
  <title>${safeTitle}</title>
  <style>
${diff2htmlCss}
  </style>
  <style media="(prefers-color-scheme: light)">
${hljsLightCss}
  </style>
  <style media="(prefers-color-scheme: dark)">
${hljsDarkCss}
  </style>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #ffffff;
      --fg: #1f2328;
      --muted: #59636e;
      --border: #d0d7de;
      --toolbar: #f6f8fa;
      --btn-bg: #ffffff;
      --btn-active: #0969da;
      --btn-active-fg: #ffffff;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0d1117;
        --fg: #e6edf3;
        --muted: #8b949e;
        --border: #30363d;
        --toolbar: #161b22;
        --btn-bg: #21262d;
        --btn-active: #1f6feb;
        --btn-active-fg: #ffffff;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 0;
      background: var(--bg);
      color: var(--fg);
      font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 13px;
    }
    .diff-toolbar {
      position: sticky;
      top: 0;
      z-index: 20;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 8px 12px;
      background: var(--toolbar);
      border-bottom: 1px solid var(--border);
    }
    .diff-toolbar-title {
      font-weight: 600;
      font-size: 13px;
    }
    .diff-toolbar-actions {
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .diff-btn {
      appearance: none;
      border: 1px solid var(--border);
      background: var(--btn-bg);
      color: var(--fg);
      border-radius: 6px;
      padding: 4px 10px;
      font-size: 12px;
      cursor: pointer;
    }
    .diff-btn[aria-pressed="true"] {
      background: var(--btn-active);
      border-color: var(--btn-active);
      color: var(--btn-active-fg);
    }
    #diff-root {
      padding: 10px 12px 24px;
    }
    .diff-empty {
      padding: 24px;
      text-align: center;
      color: var(--muted);
      border: 1px dashed var(--border);
      border-radius: 8px;
    }
  </style>
</head>
<body>
  <div class="diff-toolbar">
    <span class="diff-toolbar-title">${safeTitle}</span>
    <div class="diff-toolbar-actions" role="group" aria-label="Diff view mode">
      <button type="button" id="btn-sbs" class="diff-btn" aria-pressed="true">Side-by-Side</button>
      <button type="button" id="btn-line" class="diff-btn" aria-pressed="false">Unified</button>
    </div>
  </div>
  <main id="diff-root">${isEmpty ? '<div class="diff-empty">No diff changes recorded.</div>' : ""}</main>
  <script>
${diff2htmlUiJs}
  </script>
  <script>
    (function () {
      var diffText = ${diffJson};
      if (!diffText || !diffText.trim()) return;
      var target = document.getElementById("diff-root");
      var btnSbs = document.getElementById("btn-sbs");
      var btnLine = document.getElementById("btn-line");
      var prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
      var currentFormat = "side-by-side";

      function render(format) {
        currentFormat = format;
        btnSbs.setAttribute("aria-pressed", String(format === "side-by-side"));
        btnLine.setAttribute("aria-pressed", String(format === "line-by-line"));
        target.innerHTML = "";
        var ui = new Diff2HtmlUI(target, diffText, {
          drawFileList: true,
          fileListToggle: true,
          fileListStartVisible: true,
          fileContentToggle: true,
          matching: "words",
          outputFormat: format,
          synchronisedScroll: true,
          highlight: true,
          renderNothingWhenEmpty: false,
          stickyFileHeaders: true,
          colorScheme: prefersDark ? "dark" : "light"
        });
        ui.draw();
        ui.highlightCode();
        ui.fileListToggle(true);
      }

      btnSbs.addEventListener("click", function () {
        if (currentFormat !== "side-by-side") render("side-by-side");
      });
      btnLine.addEventListener("click", function () {
        if (currentFormat !== "line-by-line") render("line-by-line");
      });
      render("side-by-side");
    })();
  </script>
</body>
</html>
`;
}

const { inputPath, outputPath, title } = parseArgs(process.argv.slice(2));
const diffText = await readDiffInput(inputPath);
const html = buildHtml(diffText, title);

if (outputPath) {
    writeFileSync(outputPath, html, "utf-8");
} else {
    process.stdout.write(html);
}
