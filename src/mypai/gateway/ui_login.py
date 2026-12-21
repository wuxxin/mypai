"""Minimal server-rendered static HTML login page for :22085/ui/login.

Strict security invariants:
- Zero inline scripts (compatible with ``script-src 'none'`` strict CSP).
- Zero meta CSRF token injection (CSRF is fetched via authenticated ``GET /ui/session``).
- Preserves KeePassXC browser autofill for ``mypai@gateway-ui.localhost``.
- Unauthenticated browsers never receive the Svelte 5 SPA bundle.
"""

from __future__ import annotations

import html

_LOGIN_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="dark light" />
  <title>Sign In · MyPAI Control Plane</title>
  <style>
    :root {{
      color-scheme: dark light;
      --bg: light-dark(#f6f8fa, #0b0f17);
      --card: light-dark(#ffffff, #131926);
      --border: light-dark(#d0d7de, #242d3f);
      --text: light-dark(#1f2328, #e6edf3);
      --muted: light-dark(#57606a, #8b949e);
      --accent: light-dark(#0969da, #58a6ff);
      --bad: light-dark(#cf222e, #f85149);
      --bad-bg: light-dark(rgba(207, 34, 46, 0.1), rgba(248, 81, 73, 0.14));
      --input-bg: light-dark(#f6f8fa, #0d1117);
    }}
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
      box-shadow: 0 10px 30px rgba(0, 0, 0, 0.22);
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
    <h1>MyPAI Control Plane</h1>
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


def render_login_page(
    *,
    error: str | None = None,
    next_path: str = "/ui",
    default_username: str = "mypai",
) -> str:
    """Render the zero-JS, strict-CSP static login page for GET/POST /ui/login."""
    err_html = ""
    if error:
        err_html = f'<div class="alert" role="alert">{html.escape(error)}</div>'
    safe_next = html.escape(next_path, quote=True)
    safe_user = html.escape(default_username, quote=True)
    return _LOGIN_HTML_TEMPLATE.format(
        err_html=err_html,
        safe_next=safe_next,
        safe_user=safe_user,
    )


__all__ = ["render_login_page"]
