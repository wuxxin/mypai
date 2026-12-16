"""Zero-build-step HTML/CSS/JS templates for :22085/ui Control Plane and /ui/login."""

from __future__ import annotations

import html
import json


def render_login_html(
    *,
    error: str | None = None,
    next_path: str = "/ui",
    default_username: str = "mypai",
) -> str:
    """Render the KeePassXC-autofillable login page (GET /ui/login)."""
    err_html = ""
    if error:
        err_html = f'<div class="alert" role="alert">{html.escape(error)}</div>'
    safe_next = html.escape(next_path, quote=True)
    safe_user = html.escape(default_username, quote=True)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light dark" />
  <script>
    try {{
      var s = localStorage.getItem("mypai-color-scheme");
      if (s === "light" || s === "dark") document.querySelector('meta[name="color-scheme"]').content = s;
    }} catch (e) {{}}
  </script>
  <title>Sign In · MyPAI Control Plane</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: light-dark(#f6f8fa, #0f1117);
      --card: light-dark(#ffffff, #171b24);
      --border: light-dark(#d0d7de, #262d3d);
      --text: light-dark(#1f2328, #e6edf3);
      --muted: light-dark(#57606a, #8b949e);
      --accent: light-dark(#0969da, #58a6ff);
      --bad: light-dark(#cf222e, #f85149);
      --bad-bg: light-dark(rgba(207, 34, 46, 0.1), rgba(248, 81, 73, 0.14));
      --input-bg: light-dark(#f6f8fa, #0d1117);
    }}
    :root:has(> head > meta[name="color-scheme"][content="dark"]) {{ color-scheme: dark; }}
    :root:has(> head > meta[name="color-scheme"][content="light"]) {{ color-scheme: light; }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: var(--bg);
      color: var(--text);
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      padding: 20px;
    }}
    .card {{
      width: 100%;
      max-width: 390px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 28px 24px;
      box-shadow: 0 8px 28px rgba(0, 0, 0, 0.16);
    }}
    h1 {{
      margin: 0 0 6px;
      font-size: 1.25rem;
    }}
    .sub {{
      margin: 0 0 20px;
      color: var(--muted);
      font-size: 0.88rem;
      line-height: 1.45;
    }}
    .alert {{
      background: var(--bad-bg);
      border: 1px solid var(--bad);
      color: var(--bad);
      border-radius: 8px;
      padding: 10px 12px;
      font-size: 0.85rem;
      margin-bottom: 16px;
    }}
    label {{
      display: block;
      font-size: 0.82rem;
      font-weight: 600;
      margin-bottom: 6px;
      color: var(--muted);
    }}
    input[type="text"], input[type="password"] {{
      width: 100%;
      padding: 10px 12px;
      margin-bottom: 14px;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--input-bg);
      color: var(--text);
      font-size: 0.95rem;
    }}
    input:focus {{
      outline: 2px solid var(--accent);
      outline-offset: 1px;
    }}
    button {{
      width: 100%;
      padding: 10px 14px;
      border: none;
      border-radius: 8px;
      background: var(--accent);
      color: #fff;
      font-size: 0.95rem;
      font-weight: 600;
      cursor: pointer;
    }}
    button:hover {{ filter: brightness(1.08); }}
    .hint {{
      margin-top: 16px;
      font-size: 0.78rem;
      color: var(--muted);
      text-align: center;
      line-height: 1.4;
    }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.76rem;
    }}
  </style>
</head>
<body>
  <main class="card">
    <h1>🏠 MyPAI Control Plane</h1>
    <p class="sub">Sign in with your gateway UI credential or open via the <strong>MyPAI Control Plane</strong> desktop launcher.</p>
    {err_html}
    <form method="post" action="/ui/login">
      <input type="hidden" name="next" value="{safe_next}" />
      <label for="username">Username</label>
      <input id="username" name="username" type="text" value="{safe_user}" autocomplete="username" required />
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" autofocus required />
      <button type="submit">Sign In</button>
    </form>
    <p class="hint">KeePassXC entry: <code>mypai@gateway-ui.localhost</code></p>
  </main>
</body>
</html>
"""


def render_control_plane_html(csrf_token: str, *, dagu_proxy_path: str = "/dagu") -> str:
    """Render the zero-build-step 5-tab interactive Control Plane UI (GET /ui)."""
    safe_csrf = json.dumps(csrf_token)
    safe_dagu = json.dumps(dagu_proxy_path)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light dark" />
  <script>
    try {{
      var s = localStorage.getItem("mypai-color-scheme");
      if (s === "light" || s === "dark") document.querySelector('meta[name="color-scheme"]').content = s;
    }} catch (e) {{}}
  </script>
  <title>🏠 MyPAI Control Plane (:22085)</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: light-dark(#f6f8fa, #0f1117);
      --bg-subtle: light-dark(#eaeef2, #131722);
      --card: light-dark(#ffffff, #171b24);
      --border: light-dark(#d0d7de, #262d3d);
      --text: light-dark(#1f2328, #e6edf3);
      --muted: light-dark(#57606a, #8b949e);
      --ok: light-dark(#1a7f37, #3fb950);
      --warn: light-dark(#9a6700, #d29922);
      --bad: light-dark(#cf222e, #f85149);
      --accent: light-dark(#0969da, #58a6ff);
      --pill-bg: light-dark(#eaeef2, #1f2633);
      --hover-bg: light-dark(#f3f4f6, #1c2230);
      --input-bg: light-dark(#f6f8fa, #0d1117);
      --ok-bg: light-dark(rgba(26,127,55,0.12), rgba(63,185,80,0.15));
      --warn-bg: light-dark(rgba(154,103,0,0.12), rgba(210,153,34,0.16));
      --bad-bg: light-dark(rgba(207,34,46,0.12), rgba(248,81,73,0.16));
      --accent-bg: light-dark(rgba(9,105,218,0.1), rgba(88,166,255,0.15));
    }}
    :root:has(> head > meta[name="color-scheme"][content="dark"]) {{ color-scheme: dark; }}
    :root:has(> head > meta[name="color-scheme"][content="light"]) {{ color-scheme: light; }}

    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 16px 20px 44px;
      background: var(--bg);
      color: var(--text);
      font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      font-size: 14px;
      line-height: 1.45;
    }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.84em;
    }}

    .header {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 12px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }}
    .brand h1 {{
      margin: 0;
      font-size: 1.18rem;
      letter-spacing: -0.01em;
    }}
    .controls {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .btn, .select {{
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 7px;
      padding: 5px 10px;
      font-size: 0.82rem;
      cursor: pointer;
    }}
    .btn:hover {{ background: var(--hover-bg); }}
    .btn:disabled {{ opacity: 0.5; cursor: not-allowed; }}
    .btn-ok {{ border-color: var(--ok); color: var(--ok); background: var(--ok-bg); }}
    .btn-warn {{ border-color: var(--warn); color: var(--warn); background: var(--warn-bg); }}
    .btn-bad {{ border-color: var(--bad); color: var(--bad); background: var(--bad-bg); }}
    .btn-accent {{ border-color: var(--accent); color: var(--accent); background: var(--accent-bg); }}

    .pill-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 12px;
    }}
    .pill-group {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .ribbon-inline {{
      font-size: 0.84rem;
      color: var(--muted);
      white-space: nowrap;
    }}
    .pill {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--pill-bg);
      border: 1px solid var(--border);
      font-size: 0.8rem;
      color: var(--text);
    }}
    .pill-btn {{ cursor: pointer; }}
    .pill-btn:hover {{ background: var(--hover-bg); }}
    .dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      display: inline-block;
      background: var(--muted);
    }}
    .dot.ok {{ background: var(--ok); }}
    .dot.warn {{ background: var(--warn); }}
    .dot.bad {{ background: var(--bad); }}

    .ribbon {{
      font-size: 0.84rem;
      color: var(--muted);
      margin-bottom: 12px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }}
    .toast {{
      position: fixed;
      right: 20px;
      bottom: 20px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 10px 14px;
      font-size: 0.85rem;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
      z-index: 50;
      max-width: 420px;
    }}
    .toast[hidden] {{ display: none; }}

    .tablist {{
      display: flex;
      overflow-x: auto;
      gap: 4px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 16px;
      scrollbar-width: thin;
    }}
    .tablist [role="tab"] {{
      position: relative;
      flex: none;
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 10px 14px;
      font-size: 0.88rem;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      white-space: nowrap;
    }}
    .tablist [role="tab"]:hover {{ color: var(--text); }}
    .tablist [role="tab"][aria-selected="true"] {{
      color: var(--accent);
    }}
    .tablist [role="tab"][aria-selected="true"]::after {{
      content: "";
      position: absolute;
      inset: auto 0 0;
      border-block-end: 3px solid var(--accent);
    }}
    .tab-badge {{
      display: inline-block;
      min-width: 18px;
      padding: 0 6px;
      border-radius: 999px;
      font-size: 0.72rem;
      text-align: center;
      background: var(--pill-bg);
      color: var(--text);
    }}
    .tab-badge.alert {{
      background: var(--warn-bg);
      color: var(--warn);
    }}

    /* Per Modern Web Guidance: no padding/border/bg on [role="tabpanel"] itself */
    [role="tabpanel"] {{
      display: block;
    }}
    .panel-inner {{
      display: flex;
      flex-direction: column;
      gap: 16px;
    }}

    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
    }}
    .card-header {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 12px;
    }}
    .card-header h2 {{
      margin: 0;
      font-size: 0.96rem;
    }}
    .muted {{ color: var(--muted); font-size: 0.82rem; }}
    .empty {{ color: var(--muted); font-style: italic; padding: 8px 0; }}

    .req-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
      gap: 12px;
    }}
    .req-card {{
      background: var(--bg-subtle);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 12px 14px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}
    .req-card.high-risk {{ border-color: var(--bad); }}
    .req-meta {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      font-size: 0.78rem;
    }}
    .badge {{
      display: inline-block;
      padding: 2px 7px;
      border-radius: 6px;
      font-size: 0.74rem;
      font-weight: 600;
      background: var(--pill-bg);
      border: 1px solid var(--border);
    }}
    .badge.ok {{ color: var(--ok); background: var(--ok-bg); border-color: var(--ok); }}
    .badge.warn {{ color: var(--warn); background: var(--warn-bg); border-color: var(--warn); }}
    .badge.bad {{ color: var(--bad); background: var(--bad-bg); border-color: var(--bad); }}
    .badge.accent {{ color: var(--accent); background: var(--accent-bg); border-color: var(--accent); }}
    .req-title {{ font-weight: 600; font-size: 0.94rem; }}
    .req-summary {{
      font-size: 0.84rem;
      color: var(--muted);
      white-space: pre-wrap;
      word-break: break-word;
      max-height: 160px;
      overflow-y: auto;
    }}
    .req-actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 4px;
    }}
    .input-inline {{
      flex: 1;
      min-width: 160px;
      padding: 5px 8px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--input-bg);
      color: var(--text);
      font-size: 0.82rem;
    }}

    .table-wrapper {{
      overflow: auto;
      max-inline-size: 100%;
      max-block-size: min(540px, 72vh);
    }}
    table {{
      width: 100%;
      border-collapse: separate;
      border-spacing: 0;
      font-size: 0.83rem;
    }}
    thead {{
      position: sticky;
      inset-block-start: 0;
      z-index: 1;
      background: var(--card);
    }}
    th, td {{
      text-align: left;
      padding: 7px 10px;
      border-bottom: 1px solid var(--border);
      vertical-align: top;
    }}
    th {{
      color: var(--muted);
      font-weight: 600;
      font-size: 0.76rem;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      white-space: nowrap;
    }}
    tbody tr.clickable {{ cursor: pointer; }}
    tbody tr.clickable:hover {{ background: var(--hover-bg); }}
    tbody tr.selected-row {{ background: var(--accent-bg); }}

    .filter-bar {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }}
    .proc-tree {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.78rem;
      line-height: 1.5;
      overflow-x: auto;
    }}
    .proc-unit-group {{
      margin-bottom: 12px;
      padding-bottom: 8px;
      border-bottom: 1px dashed var(--border);
    }}
    .proc-unit-title {{
      font-weight: 700;
      margin-bottom: 4px;
      color: var(--accent);
    }}
    .proc-line {{
      white-space: pre;
      color: var(--text);
    }}
    .proc-cmd {{ color: var(--muted); }}
  </style>
</head>
<body>
  <header class="header">
    <div class="brand">
      <h1>🏠 MyPAI</h1>
      <span id="sse-pill" class="pill" title="Server-Sent Events live stream">
        <span id="sse-dot" class="dot warn"></span>
        <span id="sse-label">Connecting…</span>
      </span>
      <span id="status-ribbon" class="ribbon-inline">Loading…</span>
    </div>
    <div class="controls">
      <button type="button" id="presence-btn" class="pill pill-btn" title="Click to toggle manual DND">
        <span id="presence-dot" class="dot"></span>
        <span id="presence-label">Presence: …</span>
      </button>
      <span id="last-event" class="muted" title="Last gateway activity"></span>
      <select id="autopoll-select" class="select" aria-label="Auto-poll interval" title="Auto-poll interval">
        <option value="0" selected>Off (SSE)</option>
        <option value="10">Poll: 10s</option>
        <option value="30">Poll: 30s</option>
      </select>
      <button type="button" id="refresh-btn" class="btn">↻ Refresh</button>
      <select id="theme-select" class="select" aria-label="Color theme">
        <option value="system">Theme: System</option>
        <option value="light">Theme: Light</option>
        <option value="dark">Theme: Dark</option>
      </select>
      <button type="button" id="logout-btn" class="btn btn-bad">Sign Out</button>
    </div>
  </header>

  <div class="pill-row">
    <div id="daemon-pills" class="pill-group"></div>
    <span id="updated-at" class="muted"></span>
  </div>

  <div class="tablist" role="tablist" aria-label="Control Plane Sections">
    <button type="button" role="tab" id="tab-approvals" aria-selected="true" data-panel="panel-approvals">
      Approvals &amp; Questions <span id="badge-approvals" class="tab-badge">0</span>
    </button>
    <button type="button" role="tab" id="tab-sessions" aria-selected="false" data-panel="panel-sessions">
      Sessions <span id="badge-sessions" class="tab-badge">0</span>
    </button>
    <button type="button" role="tab" id="tab-activity" aria-selected="false" data-panel="panel-activity">
      Activity <span id="badge-activity" class="tab-badge">0</span>
    </button>
    <button type="button" role="tab" id="tab-processes" aria-selected="false" data-panel="panel-processes">
      Processes <span id="badge-processes" class="tab-badge">0</span>
    </button>
    <button type="button" role="tab" id="tab-inference" aria-selected="false" data-panel="panel-inference">
      Inference <span id="badge-inference" class="tab-badge">0</span>
    </button>
  </div>

  <section id="panel-approvals" role="tabpanel" aria-labelledby="tab-approvals" tabindex="0">
    <div class="panel-inner">
      <div class="card">
        <div class="card-header">
          <h2>Pending &amp; Parked Approvals / Questions</h2>
          <div class="filter-bar">
            <button type="button" id="park-all-btn" class="btn btn-warn">⏸ Park All</button>
            <button type="button" id="unpark-all-btn" class="btn btn-accent">▶ Resume Parked</button>
          </div>
        </div>
        <div id="open-requests-container" class="req-grid"></div>
      </div>
      <div class="card">
        <div class="card-header">
          <h2>Recent History (Last 15 Resolved)</h2>
          <div class="filter-bar">
            <select id="history-filter" class="select" aria-label="Filter recent history">
              <option value="all">All statuses</option>
              <option value="approved">Approved</option>
              <option value="answered">Answered</option>
              <option value="denied">Denied</option>
              <option value="expired">Expired</option>
              <option value="cancelled">Cancelled</option>
            </select>
          </div>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Recent resolved approvals and questions">
          <table>
            <thead>
              <tr>
                <th>ID</th>
                <th>Kind</th>
                <th>Status</th>
                <th>Title</th>
                <th>Session</th>
                <th>Channel / By</th>
                <th>Note / Answer</th>
                <th>Resolved</th>
              </tr>
            </thead>
            <tbody id="history-tbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <section id="panel-sessions" role="tabpanel" aria-labelledby="tab-sessions" hidden="until-found">
    <div class="panel-inner">
      <div class="card">
        <div class="card-header">
          <h2>Sessions &amp; Active Agents</h2>
          <span class="muted">Click a session row to filter turn telemetry below</span>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Unified sessions and agents table">
          <table>
            <thead>
              <tr>
                <th>Session Title</th>
                <th>Type</th>
                <th>LLM</th>
                <th>Status</th>
                <th>PID</th>
                <th>Role / Approver</th>
                <th>Turns</th>
                <th>Idle Left</th>
                <th>Workspace</th>
              </tr>
            </thead>
            <tbody id="sessions-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <h2 id="telemetry-heading">Recent RPC Turn Telemetry</h2>
          <button type="button" id="clear-session-filter" class="btn" hidden>Clear Filter</button>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Recent RPC turn telemetry">
          <table>
            <thead>
              <tr>
                <th>Session</th>
                <th>Turn</th>
                <th>Status</th>
                <th>Elapsed</th>
                <th>Tools</th>
                <th>Started</th>
              </tr>
            </thead>
            <tbody id="telemetry-tbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <section id="panel-activity" role="tabpanel" aria-labelledby="tab-activity" hidden="until-found">
    <div class="panel-inner">
      <div class="card">
        <div class="card-header">
          <h2>Deferred Digest Queue</h2>
          <div class="filter-bar">
            <button type="button" id="deliver-digest-btn" class="btn btn-accent">📬 Deliver Digest Now</button>
            <button type="button" id="mark-digest-btn" class="btn">✓ Mark Read</button>
          </div>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Deferred digest queue">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Source</th>
                <th>Priority</th>
                <th>Title &amp; Body</th>
                <th>Session</th>
              </tr>
            </thead>
            <tbody id="digest-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <h2>Routing &amp; Notification Feed</h2>
          <div class="filter-bar">
            <input id="activity-search" class="input-inline" type="search" placeholder="Filter events…" aria-label="Filter routing events" />
          </div>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Routing and notification feed">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Kind</th>
                <th>Channel</th>
                <th>Source</th>
                <th>Session</th>
                <th>Summary</th>
              </tr>
            </thead>
            <tbody id="events-tbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <section id="panel-processes" role="tabpanel" aria-labelledby="tab-processes" hidden="until-found">
    <div class="panel-inner">
      <div class="card">
        <div class="card-header">
          <h2>Systemd Services &amp; Timers</h2>
          <span id="units-summary" class="muted"></span>
        </div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Systemd services and timers">
          <table>
            <thead>
              <tr>
                <th>Unit</th>
                <th>Kind</th>
                <th>State</th>
                <th>PID</th>
                <th>Memory</th>
                <th>Slice / Schedule</th>
              </tr>
            </thead>
            <tbody id="units-tbody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-header">
          <h2>Cgroup Process Tree</h2>
          <span id="procs-summary" class="muted"></span>
        </div>
        <div id="procs-container" class="proc-tree"></div>
      </div>
    </div>
  </section>

  <section id="panel-inference" role="tabpanel" aria-labelledby="tab-inference" hidden="until-found">
    <div class="panel-inner">
      <div class="card">
        <div class="card-header">
          <h2>Local Inference Router (:21080)</h2>
          <a id="inference-ui-link" class="btn btn-accent" href="http://127.0.0.1:21080/ui" target="_blank" rel="noopener">
            Open Inference UI ↗
          </a>
        </div>
        <div id="inference-meta" class="pill-row"></div>
        <div class="table-wrapper" tabindex="0" role="region" aria-label="Local inference models">
          <table>
            <thead>
              <tr>
                <th>Model ID</th>
                <th>Owner</th>
                <th>Type</th>
              </tr>
            </thead>
            <tbody id="inference-tbody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </section>

  <div id="toast" class="toast" role="status" aria-live="polite" hidden></div>

  <script>
    const CSRF_TOKEN = {safe_csrf};
    const DAGU_PROXY_PATH = {safe_dagu};

    let state = null;
    let activeTabId = "tab-approvals";
    let selectedSessionFilter = null;
    let autoPollTimer = null;
    let sseSource = null;
    let refreshTimer = null;
    let inFlight = false;
    let hostSnapshotLoaded = false;
    let lastActivityIso = null;
    let lastActivityTopic = null;

    function el(tag, attrs, ...children) {{
      const node = document.createElement(tag);
      if (attrs) {{
        for (const [k, v] of Object.entries(attrs)) {{
          if (v === null || v === undefined || v === false) continue;
          if (k === "className") node.className = v;
          else if (k === "text") node.textContent = String(v);
          else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
          else node.setAttribute(k, v === true ? "" : String(v));
        }}
      }}
      for (const ch of children) {{
        if (ch === null || ch === undefined || ch === false) continue;
        if (typeof ch === "string" || typeof ch === "number") node.appendChild(document.createTextNode(String(ch)));
        else node.appendChild(ch);
      }}
      return node;
    }}

    function showToast(msg, isError) {{
      const t = document.getElementById("toast");
      t.textContent = msg;
      t.style.borderColor = isError ? "var(--bad)" : "var(--border)";
      t.hidden = false;
      clearTimeout(t._hideTimer);
      t._hideTimer = setTimeout(() => {{ t.hidden = true; }}, 4000);
    }}

    function fmtTime(iso) {{
      if (!iso) return "—";
      try {{
        const d = new Date(iso);
        if (isNaN(d.getTime())) return String(iso);
        return d.toLocaleTimeString([], {{ hour: "2-digit", minute: "2-digit", second: "2-digit" }});
      }} catch (e) {{
        return String(iso);
      }}
    }}

    function fmtActivity(iso) {{
      if (!iso) return "";
      try {{
        const d = new Date(iso);
        if (isNaN(d.getTime())) return String(iso);
        const diffSec = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
        if (diffSec < 60) return "just now";
        if (diffSec < 3600) return Math.floor(diffSec / 60) + " min ago";
        return d.toLocaleTimeString([], {{ hour: "2-digit", minute: "2-digit", second: "2-digit" }});
      }} catch (e) {{
        return String(iso);
      }}
    }}

    function updateLastActivityLabel() {{
      const elNode = document.getElementById("last-event");
      if (!lastActivityIso) {{
        elNode.textContent = "";
        return;
      }}
      elNode.textContent = "Last Activity: " + fmtActivity(lastActivityIso);
      const topicSuffix = lastActivityTopic ? (" (" + lastActivityTopic + ")") : "";
      elNode.title = "Last activity" + topicSuffix + ": " + fmtTime(lastActivityIso);
    }}
    setInterval(updateLastActivityLabel, 30000);

    function fmtDur(secs) {{
      if (secs === null || secs === undefined) return "—";
      const s = Math.max(0, Math.round(Number(secs)));
      if (s < 60) return s + "s";
      if (s < 3600) return Math.floor(s / 60) + "m " + (s % 60) + "s";
      return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m";
    }}

    function turnElapsedSecs(turn) {{
      if (turn.duration_ms !== null && turn.duration_ms !== undefined) return turn.duration_ms / 1000;
      // A running turn has no duration yet; count from its start time.
      if (turn.status === "running" && turn.started_at) {{
        const started = new Date(turn.started_at).getTime();
        if (!isNaN(started)) return Math.max(0, (Date.now() - started) / 1000);
      }}
      return null;
    }}

    // SSE topics rebuild the approval/ask cards, so a typed note must survive a render:
    // text is kept per stable control id, and focus plus caret position are restored after it.
    const inputValues = new Map();

    function trackedInput(tag, id, attrs) {{
      const node = el(tag, Object.assign({{ id }}, attrs));
      if (inputValues.has(id)) node.value = inputValues.get(id);
      node.addEventListener("input", () => inputValues.set(id, node.value));
      return node;
    }}

    function captureFocus() {{
      const a = document.activeElement;
      if (!a || !a.id) return null;
      const tag = String(a.tagName).toUpperCase();
      if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") return null;
      let start = null;
      let end = null;
      try {{
        start = a.selectionStart;
        end = a.selectionEnd;
      }} catch (e) {{}}
      return {{ id: a.id, start: start, end: end }};
    }}

    function restoreFocus(spot) {{
      if (!spot) return;
      const node = document.getElementById(spot.id);
      if (!node || node === document.activeElement) return;
      node.focus({{ preventScroll: true }});
      if (spot.start !== null && spot.end !== null) {{
        try {{ node.setSelectionRange(spot.start, spot.end); }} catch (e) {{}}
      }}
    }}

    // Theme management (Modern Web Guidance: <meta name="color-scheme"> + storage sync)
    const themeSelect = document.getElementById("theme-select");
    function applyTheme(val) {{
      const meta = document.querySelector('meta[name="color-scheme"]');
      if (val === "light" || val === "dark") {{
        meta.content = val;
        themeSelect.value = val;
      }} else {{
        meta.content = "light dark";
        themeSelect.value = "system";
      }}
    }}
    try {{
      applyTheme(localStorage.getItem("mypai-color-scheme") || "system");
    }} catch (e) {{}}
    themeSelect.addEventListener("change", () => {{
      const v = themeSelect.value;
      try {{
        if (v === "system") localStorage.removeItem("mypai-color-scheme");
        else localStorage.setItem("mypai-color-scheme", v);
      }} catch (e) {{}}
      applyTheme(v);
    }});
    window.addEventListener("storage", (ev) => {{
      if (ev.key === "mypai-color-scheme") applyTheme(ev.newValue || "system");
    }});

    // Accessible Tabs with keyboard navigation and hidden="until-found"
    const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
    const panels = Array.from(document.querySelectorAll('[role="tabpanel"]'));

    function activateTab(tab, focusTab) {{
      activeTabId = tab.id;
      for (const t of tabs) {{
        const selected = t === tab;
        t.setAttribute("aria-selected", selected ? "true" : "false");
        t.tabIndex = selected ? 0 : -1;
      }}
      for (const p of panels) {{
        const show = p.id === tab.dataset.panel;
        if (show) {{
          p.removeAttribute("hidden");
          p.tabIndex = 0;
        }} else {{
          p.setAttribute("hidden", "until-found");
          p.removeAttribute("tabindex");
        }}
      }}
      if (focusTab) tab.focus();
      if ((tab.id === "tab-processes" || tab.id === "tab-inference") && !hostSnapshotLoaded) {{
        loadOverview(true);
      }}
    }}

    for (const tab of tabs) {{
      tab.addEventListener("click", () => activateTab(tab, false));
      tab.addEventListener("keydown", (ev) => {{
        const idx = tabs.indexOf(tab);
        if (ev.key === "ArrowRight") {{ ev.preventDefault(); activateTab(tabs[(idx + 1) % tabs.length], true); }}
        else if (ev.key === "ArrowLeft") {{ ev.preventDefault(); activateTab(tabs[(idx - 1 + tabs.length) % tabs.length], true); }}
        else if (ev.key === "Home") {{ ev.preventDefault(); activateTab(tabs[0], true); }}
        else if (ev.key === "End") {{ ev.preventDefault(); activateTab(tabs[tabs.length - 1], true); }}
      }});
    }}
    for (const panel of panels) {{
      panel.addEventListener("beforematch", () => {{
        const tab = tabs.find((t) => t.dataset.panel === panel.id);
        if (tab) activateTab(tab, false);
      }});
    }}

    // Authenticated CSRF-protected mutation helper
    async function postAction(payload, endpoint) {{
      const url = endpoint || "/ui/actions";
      const resp = await fetch(url, {{
        method: "POST",
        credentials: "same-origin",
        headers: {{
          "Content-Type": "application/json",
          "X-UI-CSRF": CSRF_TOKEN,
        }},
        body: JSON.stringify(payload || {{}}),
      }});
      if (resp.status === 401) {{
        window.location.href = "/ui/login";
        return null;
      }}
      const data = await resp.json().catch(() => ({{}}));
      if (!resp.ok) {{
        showToast(data.error || ("Action failed (HTTP " + resp.status + ")"), true);
        return null;
      }}
      return data;
    }}

    async function loadOverview(includeHost) {{
      if (inFlight) return;
      inFlight = true;
      const wantHost = includeHost === true || activeTabId === "tab-processes" || activeTabId === "tab-inference";
      try {{
        const resp = await fetch("/ui/overview?include_host=" + (wantHost ? "1" : "0"), {{
          credentials: "same-origin",
          cache: "no-store",
        }});
        if (resp.status === 401) {{
          window.location.href = "/ui/login";
          return;
        }}
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const next = await resp.json();
        if (wantHost) {{
          hostSnapshotLoaded = true;
        }} else if (state) {{
          // Preserve cached host snapshots when doing lightweight SSE updates
          if (!next.mypai_units && state.mypai_units) next.mypai_units = state.mypai_units;
          if (!next.mypai_procs && state.mypai_procs) next.mypai_procs = state.mypai_procs;
          if (next.inference && next.inference.skipped && state.inference && !state.inference.skipped) {{
            next.inference = state.inference;
          }}
          if (next.daemons && state.daemons) {{
            for (const key of ["local_router", "dagu", "pulse", "syncthing"]) {{
              if (next.daemons[key] && next.daemons[key].skipped && state.daemons[key] && !state.daemons[key].skipped) {{
                next.daemons[key] = state.daemons[key];
              }}
            }}
          }}
        }}
        state = next;
        renderAll();
      }} catch (err) {{
        document.getElementById("updated-at").textContent = "Error: " + err.message;
      }} finally {{
        inFlight = false;
      }}
    }}

    function scheduleLightweightRefresh() {{
      clearTimeout(refreshTimer);
      refreshTimer = setTimeout(() => loadOverview(false), 180);
    }}

    // Zero-polling SSE stream
    function connectSse() {{
      if (sseSource) {{
        sseSource.close();
        sseSource = null;
      }}
      const dot = document.getElementById("sse-dot");
      const label = document.getElementById("sse-label");
      sseSource = new EventSource("/ui/events");
      sseSource.addEventListener("connected", (ev) => {{
        dot.className = "dot ok";
        label.textContent = "Live";
        try {{
          const d = JSON.parse(ev.data);
          if (d.ts && !lastActivityIso) {{
            lastActivityIso = d.ts;
            updateLastActivityLabel();
          }}
        }} catch (e) {{}}
      }});
      const onTopic = (ev) => {{
        dot.className = "dot ok";
        label.textContent = "Live";
        try {{
          const d = JSON.parse(ev.data);
          if (d.ts) {{
            lastActivityIso = d.ts;
            lastActivityTopic = ev.type;
            updateLastActivityLabel();
          }}
        }} catch (e) {{}}
        scheduleLightweightRefresh();
      }};
      for (const topic of ["approvals", "asks", "notifications", "digest", "presence", "sessions", "telemetry", "events", "dagu"]) {{
        sseSource.addEventListener(topic, onTopic);
      }}
      sseSource.onerror = () => {{
        dot.className = "dot warn";
        label.textContent = "Reconnecting…";
      }};
    }}

    // Render Header, Pills, and Tabs
    function renderAll() {{
      if (!state) return;
      const focusSpot = captureFocus();
      document.getElementById("status-ribbon").textContent = state.status_ribbon || "";
      document.getElementById("updated-at").textContent = "Updated " + fmtTime(state.generated_at);
      if (state.last_event_ts && !lastActivityIso) {{
        lastActivityIso = state.last_event_ts;
      }}
      updateLastActivityLabel();

      // Presence pill
      const p = state.presence || {{}};
      const pDot = document.getElementById("presence-dot");
      const pLbl = document.getElementById("presence-label");
      const dndOn = Boolean(p.manual_dnd || p.dnd_active);
      pDot.className = "dot " + (dndOn ? "warn" : (p.desktop_active ? "ok" : ""));
      pLbl.textContent = dndOn ? "DND: ON (Click to resume)" : ("Presence: " + (p.effective_mode || p.mode || "active"));

      // Service pills
      const pillRow = document.getElementById("daemon-pills");
      pillRow.replaceChildren();
      const d = state.daemons || {{}};
      const pillSpecs = [
        {{ key: "gateway", label: "Gateway :22085", href: null }},
        {{ key: "dagu", label: "Workflows (Dagu) ↗", href: (d.dagu && d.dagu.proxy_url) || DAGU_PROXY_PATH }},
        {{ key: "local_router", label: "Inference :21080 ↗", href: d.local_router && d.local_router.url }},
        {{ key: "pulse", label: "Pulse :31337 ↗", href: d.pulse && d.pulse.url }},
        {{ key: "syncthing", label: "Syncthing :8384 ↗", href: d.syncthing && d.syncthing.url }},
      ];
      for (const spec of pillSpecs) {{
        const info = d[spec.key] || {{}};
        const dotCls = info.skipped ? "dot" : (info.ok ? "dot ok" : "dot bad");
        const content = [el("span", {{ className: dotCls }}), el("span", {{ text: spec.label }})];
        if (spec.href) {{
          pillRow.appendChild(el("a", {{ className: "pill", href: spec.href, target: "_blank", rel: "noopener" }}, ...content));
        }} else {{
          pillRow.appendChild(el("span", {{ className: "pill" }}, ...content));
        }}
      }}

      // Tab badges
      const openReqs = state.open_requests || [];
      const bApp = document.getElementById("badge-approvals");
      bApp.textContent = String(openReqs.length);
      bApp.className = "tab-badge" + (openReqs.length > 0 ? " alert" : "");
      document.getElementById("badge-sessions").textContent = String((state.agents || []).length);
      document.getElementById("badge-activity").textContent = String((state.deferred_notifications || []).length);
      const svcCount = state.mypai_units && state.mypai_units.services ? state.mypai_units.services.length : 0;
      document.getElementById("badge-processes").textContent = String(svcCount);
      const modelCount = state.inference && state.inference.count !== null && state.inference.count !== undefined ? state.inference.count : 0;
      document.getElementById("badge-inference").textContent = String(modelCount);

      renderApprovalsAndHistory();
      renderSessionsAndTelemetry();
      renderActivity();
      renderProcesses();
      renderInference();
      restoreFocus(focusSpot);
    }}

    function renderApprovalsAndHistory() {{
      const box = document.getElementById("open-requests-container");
      box.replaceChildren();
      const reqs = state.open_requests || [];
      const liveIds = new Set(reqs.flatMap((r) => ["req-note-" + r.id, "req-answer-" + r.id]));
      for (const id of Array.from(inputValues.keys())) {{
        if (!liveIds.has(id)) inputValues.delete(id);
      }}
      if (!reqs.length) {{
        box.appendChild(el("div", {{ className: "empty", text: "No pending or parked approvals or questions." }}));
      }} else {{
        for (const req of reqs) {{
          const isHigh = req.risk === "high";
          const card = el("article", {{ className: "req-card" + (isHigh ? " high-risk" : "") }});
          const meta = el("div", {{ className: "req-meta" }},
            el("span", {{ className: "badge accent", text: req.id }}),
            el("span", {{ className: "badge " + (req.status === "parked" ? "warn" : "ok"), text: req.status }}),
            el("span", {{ className: "badge " + (isHigh ? "bad" : ""), text: req.kind + (isHigh ? " · HIGH-RISK" : "") }}),
            req.source ? el("span", {{ className: "muted", text: "from " + req.source }}) : null,
            req.llm ? el("span", {{ className: "badge", text: req.llm }}) : null,
          );
          card.appendChild(meta);

          if (req.session_title || req.session_id) {{
            const sText = (req.session_title || "Session") + (req.session_id ? " (" + req.session_id + ")" : "");
            card.appendChild(el("div", {{ className: "muted", text: "Session: " + sText }}));
          }}
          card.appendChild(el("div", {{ className: "req-title", text: req.title || req.id }}));
          if (req.summary) {{
            card.appendChild(el("div", {{ className: "req-summary", text: req.summary }}));
          }}

          const actions = el("div", {{ className: "req-actions" }});
          if (req.kind === "approval") {{
            const noteInput = trackedInput("input", "req-note-" + req.id, {{ className: "input-inline", type: "text", placeholder: "Optional note…" }});
            actions.appendChild(noteInput);
            actions.appendChild(el("button", {{
              type: "button", className: "btn btn-ok", text: "✓ Approve Once",
              onClick: async () => {{
                const res = await postAction({{ action: "approve", request_id: req.id, note: noteInput.value || null }});
                if (res) {{ showToast("Approved " + req.id); loadOverview(false); }}
              }},
            }}));
            actions.appendChild(el("button", {{
              type: "button", className: "btn btn-bad", text: "✕ Deny",
              onClick: async () => {{
                const res = await postAction({{ action: "deny", request_id: req.id, note: noteInput.value || null }});
                if (res) {{ showToast("Denied " + req.id); loadOverview(false); }}
              }},
            }}));
            actions.appendChild(el("button", {{
              type: "button", className: "btn btn-warn", text: "⏸ Park",
              onClick: async () => {{
                const res = await postAction({{ action: "park", request_id: req.id }});
                if (res) {{ showToast("Parked " + req.id); loadOverview(false); }}
              }},
            }}));
            actions.appendChild(el("button", {{
              type: "button", className: "btn", text: "Cancel",
              onClick: async () => {{
                const res = await postAction({{ action: "cancel_approval", request_id: req.id }});
                if (res) {{ showToast("Cancelled " + req.id); loadOverview(false); }}
              }},
            }}));
          }} else {{
            const opts = Array.isArray(req.options) ? req.options : [];
            for (const opt of opts) {{
              actions.appendChild(el("button", {{
                type: "button", className: "btn btn-accent", text: String(opt),
                onClick: async () => {{
                  const res = await postAction({{ action: "answer_ask", request_id: req.id, selected_options: [String(opt)], answer: String(opt) }});
                  if (res) {{ showToast("Answered " + req.id); loadOverview(false); }}
                }},
              }}));
            }}
            const ansInput = trackedInput("input", "req-answer-" + req.id, {{ className: "input-inline", type: "text", placeholder: "Type answer…" }});
            actions.appendChild(ansInput);
            actions.appendChild(el("button", {{
              type: "button", className: "btn btn-ok", text: "Answer",
              onClick: async () => {{
                const val = ansInput.value.trim();
                if (!val) {{ showToast("Enter an answer first", true); return; }}
                const res = await postAction({{ action: "answer_ask", request_id: req.id, answer: val }});
                if (res) {{ showToast("Answered " + req.id); loadOverview(false); }}
              }},
            }}));
            actions.appendChild(el("button", {{
              type: "button", className: "btn btn-warn", text: "⏸ Park",
              onClick: async () => {{
                const res = await postAction({{ action: "park", request_id: req.id }});
                if (res) {{ showToast("Parked " + req.id); loadOverview(false); }}
              }},
            }}));
            actions.appendChild(el("button", {{
              type: "button", className: "btn", text: "Cancel",
              onClick: async () => {{
                const res = await postAction({{ action: "cancel_ask", request_id: req.id }});
                if (res) {{ showToast("Cancelled " + req.id); loadOverview(false); }}
              }},
            }}));
          }}
          card.appendChild(actions);
          box.appendChild(card);
        }}
      }}

      // Recent History table
      const hTbody = document.getElementById("history-tbody");
      hTbody.replaceChildren();
      const filter = document.getElementById("history-filter").value;
      const items = (state.recent_history || []).filter((it) => filter === "all" || it.status === filter);
      if (!items.length) {{
        hTbody.appendChild(el("tr", null, el("td", {{ colspan: 8, className: "empty", text: "No resolved items match the filter." }})));
      }} else {{
        for (const it of items) {{
          const stCls = it.status === "approved" || it.status === "answered" ? "ok" : (it.status === "denied" ? "bad" : "warn");
          const sessLbl = it.session_title || it.session_id || "—";
          hTbody.appendChild(el("tr", null,
            el("td", null, el("code", {{ text: it.id }})),
            el("td", {{ text: it.kind }}),
            el("td", null, el("span", {{ className: "badge " + stCls, text: it.status }})),
            el("td", {{ text: it.title || "—" }}),
            el("td", {{ text: sessLbl }}),
            el("td", {{ text: it.resolved_by || "—" }}),
            el("td", {{ text: it.note || "—" }}),
            el("td", {{ text: fmtTime(it.resolved_at) }}),
          ));
        }}
      }}
    }}

    function renderSessionsAndTelemetry() {{
      const sTbody = document.getElementById("sessions-tbody");
      sTbody.replaceChildren();
      const agents = state.agents || [];
      if (!agents.length) {{
        sTbody.appendChild(el("tr", null, el("td", {{ colspan: 9, className: "empty", text: "No active sessions or agents." }})));
      }} else {{
        for (const ag of agents) {{
          const key = ag.session_id || ag.id || "";
          const isSel = selectedSessionFilter && selectedSessionFilter === key;
          const tr = el("tr", {{
            className: "clickable" + (isSel ? " selected-row" : ""),
            onClick: () => {{
              selectedSessionFilter = isSel ? null : key;
              renderSessionsAndTelemetry();
            }},
          }},
            el("td", null,
              el("strong", {{ text: ag.session_title || ag.title || ag.id || "—" }}),
              ag.session_id ? el("div", {{ className: "muted", text: ag.session_id }}) : null,
            ),
            el("td", {{ text: ag.type || ag.kind || "—" }}),
            el("td", {{ text: ag.llm || "—" }}),
            el("td", null, el("span", {{ className: "badge " + (ag.status === "active" || ag.status === "running" ? "ok" : ""), text: ag.status || "—" }})),
            el("td", {{ text: ag.pid ? String(ag.pid) : "—" }}),
            el("td", {{ text: (ag.peers_role || "—") + (ag.approver ? " → " + ag.approver : "") }}),
            el("td", {{ text: ag.turn_count !== undefined && ag.turn_count !== null ? String(ag.turn_count) : "—" }}),
            el("td", {{ text: fmtDur(ag.idle_remaining_s) }}),
            el("td", {{ text: ag.cwd || "—" }}),
          );
          sTbody.appendChild(tr);
        }}
      }}

      const clearBtn = document.getElementById("clear-session-filter");
      const heading = document.getElementById("telemetry-heading");
      clearBtn.hidden = !selectedSessionFilter;
      heading.textContent = selectedSessionFilter
        ? ("Recent RPC Turn Telemetry · filtered: " + selectedSessionFilter)
        : "Recent RPC Turn Telemetry";

      const tTbody = document.getElementById("telemetry-tbody");
      tTbody.replaceChildren();
      const rows = (state.telemetry || []).filter((row) => {{
        if (!selectedSessionFilter) return true;
        return (
          row.session === selectedSessionFilter ||
          row.session_id === selectedSessionFilter ||
          "session:" + row.session === selectedSessionFilter
        );
      }});
      if (!rows.length) {{
        tTbody.appendChild(el("tr", null, el("td", {{ colspan: 6, className: "empty", text: "No recent RPC turn telemetry." }})));
      }} else {{
        for (const r of rows) {{
          tTbody.appendChild(el("tr", null,
            el("td", {{ text: r.session || r.name || "—" }}),
            el("td", {{ text: r.turn_id ? String(r.turn_id) : "—" }}),
            el("td", null, el("span", {{ className: "badge", text: r.status || (r.active ? "running" : "done") }})),
            el("td", {{ text: fmtDur(turnElapsedSecs(r)) }}),
            el("td", {{ text: r.tool_calls !== undefined && r.tool_calls !== null ? String(r.tool_calls) : "—" }}),
            el("td", {{ text: fmtTime(r.started_at) }}),
          ));
        }}
      }}
    }}

    function renderActivity() {{
      const dTbody = document.getElementById("digest-tbody");
      dTbody.replaceChildren();
      const deferred = state.deferred_notifications || [];
      if (!deferred.length) {{
        dTbody.appendChild(el("tr", null, el("td", {{ colspan: 5, className: "empty", text: "Deferred digest queue is empty." }})));
      }} else {{
        for (const n of deferred) {{
          const text = (n.title ? n.title + " — " : "") + (n.body || "");
          dTbody.appendChild(el("tr", null,
            el("td", {{ text: fmtTime(n.created_at) }}),
            el("td", {{ text: n.source || "—" }}),
            el("td", null, el("span", {{ className: "badge", text: n.priority || "normal" }})),
            el("td", {{ text: text }}),
            el("td", {{ text: n.session_title || n.session_id || "—" }}),
          ));
        }}
      }}

      const eTbody = document.getElementById("events-tbody");
      eTbody.replaceChildren();
      const q = (document.getElementById("activity-search").value || "").trim().toLowerCase();
      const events = (state.events || []).filter((ev) => {{
        if (!q) return true;
        const hay = [ev.event_kind, ev.channel, ev.source, ev.summary, ev.session_title, ev.session_id].join(" ").toLowerCase();
        return hay.includes(q);
      }});
      if (!events.length) {{
        eTbody.appendChild(el("tr", null, el("td", {{ colspan: 6, className: "empty", text: "No routing or notification events." }})));
      }} else {{
        for (const ev of events) {{
          eTbody.appendChild(el("tr", null,
            el("td", {{ text: fmtTime(ev.created_at) }}),
            el("td", null, el("span", {{ className: "badge", text: ev.event_kind || "event" }})),
            el("td", {{ text: ev.channel || "—" }}),
            el("td", {{ text: ev.source || "—" }}),
            el("td", {{ text: ev.session_title || ev.session_id || "—" }}),
            el("td", {{ text: ev.summary || "—" }}),
          ));
        }}
      }}
    }}

    function renderProcesses() {{
      const uTbody = document.getElementById("units-tbody");
      uTbody.replaceChildren();
      const units = state.mypai_units;
      const uSummary = document.getElementById("units-summary");
      if (!units) {{
        uSummary.textContent = hostSnapshotLoaded ? "Desktop bridge unavailable" : "Click Refresh or open tab to load";
        uTbody.appendChild(el("tr", null, el("td", {{ colspan: 6, className: "empty", text: "No systemd unit snapshot loaded." }})));
      }} else {{
        const s = units.summary || {{}};
        const activeCnt = s.active_services !== undefined ? s.active_services : (s.active || 0);
        const totalCnt = s.total_services !== undefined ? s.total_services : activeCnt;
        uSummary.textContent = activeCnt + "/" + totalCnt + " active · " + (s.total_memory_mib || 0) + " MiB total";
        const allUnits = [
          ...(units.targets || []).map((u) => ({{ ...u, _kind: "target" }})),
          ...(units.services || []).map((u) => ({{ ...u, _kind: "service" }})),
          ...(units.timers || []).map((u) => ({{ ...u, _kind: "timer" }})),
          ...(units.slices || []).map((u) => ({{ ...u, _kind: "slice" }})),
        ];
        for (const u of allUnits) {{
          const ok = u.active_state === "active";
          const sched = u.next_elapse || u.slice || "—";
          uTbody.appendChild(el("tr", null,
            el("td", null, el("code", {{ text: u.id || u.name || "—" }})),
            el("td", {{ text: u._kind }}),
            el("td", null, el("span", {{ className: "badge " + (ok ? "ok" : "warn"), text: (u.active_state || "?") + (u.sub_state ? " (" + u.sub_state + ")" : "") }})),
            el("td", {{ text: u.main_pid ? String(u.main_pid) : "—" }}),
            el("td", {{ text: u.memory_mib !== null && u.memory_mib !== undefined ? (u.memory_mib + " MiB") : "—" }}),
            el("td", {{ text: sched }}),
          ));
        }}
      }}

      const pBox = document.getElementById("procs-container");
      pBox.replaceChildren();
      const procs = state.mypai_procs;
      const pSummary = document.getElementById("procs-summary");
      if (!procs) {{
        pSummary.textContent = "";
        pBox.appendChild(el("div", {{ className: "empty", text: "No cgroup process tree loaded." }}));
      }} else {{
        const ps = procs.summary || {{}};
        const procCnt = ps.total_processes !== undefined ? ps.total_processes : (ps.process_count || 0);
        const unitCnt = ps.unit_count !== undefined ? (" · " + ps.unit_count + " units") : "";
        pSummary.textContent = procCnt + " procs" + unitCnt + " · " + (ps.total_rss_mib || 0) + " MiB RSS";

        const rawTree = procs.tree;
        const byUnitMeta = procs.by_unit || {{}};
        const grouped = new Map();
        if (Array.isArray(rawTree)) {{
          for (const node of rawTree) {{
            if (!node || typeof node !== "object") continue;
            const uname = node.unit || procs.slice || "mypai.slice";
            if (!grouped.has(uname)) grouped.set(uname, []);
            grouped.get(uname).push(node);
          }}
        }} else if (rawTree && typeof rawTree === "object") {{
          for (const [uname, nodes] of Object.entries(rawTree)) {{
            grouped.set(uname, Array.isArray(nodes) ? nodes : [nodes]);
          }}
        }}

        const unitNames = Array.from(grouped.keys()).sort();
        if (!unitNames.length) {{
          pBox.appendChild(el("div", {{ className: "empty", text: "No processes in slice." }}));
        }} else {{
          function appendNodes(parentEl, nodes, depth) {{
            if (!Array.isArray(nodes)) return;
            for (const n of nodes) {{
              if (!n || typeof n !== "object") continue;
              const indent = "  ".repeat(depth) + (depth > 0 ? "└─ " : "");
              const line = el("div", {{ className: "proc-line" }},
                indent + "[" + n.pid + "] " + (n.comm || "?") + " (" + (n.rss_mib || 0) + " MiB) ",
                el("span", {{ className: "proc-cmd", text: n.cmdline || "" }}),
              );
              parentEl.appendChild(line);
              if (Array.isArray(n.children) && n.children.length) appendNodes(parentEl, n.children, depth + 1);
            }}
          }}
          for (const unitName of unitNames) {{
            const meta = byUnitMeta[unitName];
            const titleText = meta
              ? (unitName + " · " + meta.count + " proc" + (meta.count === 1 ? "" : "s") + " · " + meta.rss_mib + " MiB")
              : unitName;
            const grp = el("div", {{ className: "proc-unit-group" }},
              el("div", {{ className: "proc-unit-title", text: titleText }}),
            );
            appendNodes(grp, grouped.get(unitName) || [], 0);
            pBox.appendChild(grp);
          }}
        }}
      }}
    }}

    function renderInference() {{
      const inf = state.inference || {{}};
      const link = document.getElementById("inference-ui-link");
      if (inf.ui_url) link.href = inf.ui_url;

      const meta = document.getElementById("inference-meta");
      meta.replaceChildren(
        el("span", {{ className: "pill" }},
          el("span", {{ className: "dot " + (inf.skipped ? "" : (inf.ok ? "ok" : "bad")) }}),
          el("span", {{ text: inf.skipped ? "Not probed yet" : (inf.ok ? "Online" : "Offline") }}),
        ),
        inf.latency_ms !== null && inf.latency_ms !== undefined
          ? el("span", {{ className: "pill", text: "Latency: " + inf.latency_ms + " ms" }})
          : null,
        inf.count !== null && inf.count !== undefined
          ? el("span", {{ className: "pill", text: "Models: " + inf.count }})
          : null,
      );

      const tbody = document.getElementById("inference-tbody");
      tbody.replaceChildren();
      const models = inf.models || [];
      if (!models.length) {{
        tbody.appendChild(el("tr", null, el("td", {{ colspan: 3, className: "empty", text: inf.skipped ? "Click Refresh to probe :21080/v1/models." : "No models reported by :21080." }})));
      }} else {{
        for (const m of models) {{
          tbody.appendChild(el("tr", null,
            el("td", null, el("code", {{ text: m.id }})),
            el("td", {{ text: m.owned_by || "local" }}),
            el("td", {{ text: m.object || "model" }}),
          ));
        }}
      }}
    }}

    // Header & panel button wiring
    document.getElementById("refresh-btn").addEventListener("click", () => loadOverview(true));
    document.getElementById("presence-btn").addEventListener("click", async () => {{
      const p = (state && state.presence) || {{}};
      const nextEnabled = !Boolean(p.manual_dnd);
      const res = await postAction({{ enabled: nextEnabled }}, "/ui/presence");
      if (res) {{
        showToast(nextEnabled ? "Manual DND enabled" : "Manual DND disabled");
        loadOverview(false);
      }}
    }});
    document.getElementById("logout-btn").addEventListener("click", async () => {{
      await postAction({{}}, "/ui/logout");
      window.location.href = "/ui/login";
    }});
    document.getElementById("park-all-btn").addEventListener("click", async () => {{
      const res = await postAction({{ action: "park" }});
      if (res) {{ showToast("Parked all pending requests"); loadOverview(false); }}
    }});
    document.getElementById("unpark-all-btn").addEventListener("click", async () => {{
      const res = await postAction({{ action: "unpark" }});
      if (res) {{ showToast("Resumed parked requests"); loadOverview(false); }}
    }});
    document.getElementById("deliver-digest-btn").addEventListener("click", async () => {{
      const res = await postAction({{}}, "/ui/digest/deliver");
      if (res) {{ showToast("Delivered " + (res.count || 0) + " digest item(s)"); loadOverview(false); }}
    }});
    document.getElementById("mark-digest-btn").addEventListener("click", async () => {{
      const res = await postAction({{}}, "/ui/digest/mark-read");
      if (res) {{ showToast("Marked " + (res.count || 0) + " digest item(s) read"); loadOverview(false); }}
    }});
    document.getElementById("history-filter").addEventListener("change", renderApprovalsAndHistory);
    document.getElementById("activity-search").addEventListener("input", renderActivity);
    document.getElementById("clear-session-filter").addEventListener("click", () => {{
      selectedSessionFilter = null;
      renderSessionsAndTelemetry();
    }});

    // Opt-in auto-poll (default Off; active only when document.visibilityState === "visible")
    const autopollSelect = document.getElementById("autopoll-select");
    function configureAutoPoll() {{
      if (autoPollTimer) {{ clearInterval(autoPollTimer); autoPollTimer = null; }}
      const secs = Number(autopollSelect.value || "0");
      if (secs > 0) {{
        autoPollTimer = setInterval(() => {{
          if (document.visibilityState === "visible") loadOverview(true);
        }}, secs * 1000);
      }}
    }}
    autopollSelect.addEventListener("change", configureAutoPoll);

    // Deep-link hash support (#approvals, #sessions, #activity, #processes, #inference)
    const hashMap = {{
      "#approvals": "tab-approvals",
      "#sessions": "tab-sessions",
      "#activity": "tab-activity",
      "#processes": "tab-processes",
      "#inference": "tab-inference",
    }};
    if (hashMap[window.location.hash]) {{
      const t = document.getElementById(hashMap[window.location.hash]);
      if (t) activateTab(t, false);
    }}

    loadOverview(true);
    connectSse();
  </script>
</body>
</html>
"""
