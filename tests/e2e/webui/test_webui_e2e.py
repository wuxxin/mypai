"""Layer 2 Playwright E2E suite for MyPAI Console & WebUI.

Verifies real built Svelte 5 SPA behavior against the in-process ASGI mock Gateway:
- Strict login/auth flow & single-use ticket exchange
- All 5 primary views & conflict-free keyboard navigation
- Chat composer turn dispatch & slash-command autocomplete
- Work Board selection, inspector tabs, mutations & delete flow
- Sessions roster, live pane & inline steering
- PIM/BioFeedback & Host routing + /ui/preferences contract
- axe-core accessibility & contrast audit (0 critical violations)
- Deterministic Half (960px) / Full (1440px) x Light / Dark screenshot capture
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from tests.e2e.webui.mock_gateway import (
    MOCK_BRIDGE_TOKEN,
    MOCK_UI_PASSWORD,
    MOCK_UI_USERNAME,
    MockGatewayServer,
)


def _navigate_view(page: Any, view: str) -> None:
    """Navigate cleanly to one of the 5 primary views via the bottom dock link."""
    link = page.locator(f'footer[aria-label="Global navigation dock"] a[href="#/{view}"]').first
    link.click()
    page.wait_for_selector(f'[data-spatial-row="{view}"]', timeout=5_000)


def _set_color_scheme(page: Any, scheme: str) -> None:
    """Deterministically apply Light or Dark theme to the running SPA."""
    page.evaluate(
        """(mode) => {
            window.localStorage.setItem('mypai-color-scheme', mode);
            const html = document.documentElement;
            html.classList.remove('light', 'dark');
            html.classList.add(mode);
            html.style.colorScheme = mode;
        }""",
        scheme,
    )
    page.wait_for_timeout(120)


def _set_viewport(page: Any, width: int, height: int) -> None:
    """Resize viewport and wait for WebKit/Chromium to commit the new layout dimensions."""
    page.set_viewport_size({"width": width, "height": height})
    page.wait_for_function(
        "([w, h]) => window.innerWidth === w && window.innerHeight === h",
        arg=[width, height],
        timeout=5_000,
    )
    page.evaluate("() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))")


def _set_console_mode(page: Any, mode: str) -> None:
    """Ensure Console mode matches 'half' or 'full' via the live dock toggle."""
    root = page.locator("[data-console-mode]").first
    if root.get_attribute("data-console-mode") == mode:
        return
    toggle = page.locator('[data-testid="dock-mode-toggle"]')
    toggle.wait_for(state="visible", timeout=5_000)
    toggle.click()
    try:
        page.wait_for_selector(f'[data-console-mode="{mode}"]', timeout=2_500)
    except Exception:
        if root.get_attribute("data-console-mode") != mode:
            toggle.evaluate("el => el.click()")
            page.wait_for_selector(f'[data-console-mode="{mode}"]', timeout=5_000)


def test_login_and_ticket_auth_flow(
    playwright_browser: tuple[Any, str],
    mock_gateway: MockGatewayServer,
) -> None:
    browser, _engine = playwright_browser
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    try:
        # 1. Unauthenticated /ui redirects cleanly to strict zero-JS /ui/login
        resp = page.goto(f"{mock_gateway.base_url}/ui", wait_until="domcontentloaded")
        assert resp is not None
        assert "/ui/login" in page.url
        assert "Sign In" in page.content()

        # 2. Invalid password shows alert and never loads SPA bundle
        page.fill('input[name="username"]', MOCK_UI_USERNAME)
        page.fill('input[name="password"]', "wrong-password")
        page.click('button[type="submit"]')
        alert = page.locator('[role="alert"]')
        alert.wait_for(state="visible", timeout=5_000)
        assert "Invalid" in (alert.text_content() or "")
        assert page.locator('[data-testid="spatial-row-track"]').count() == 0

        # 3. Valid credentials establish HttpOnly cookie and bootstrap SPA
        page.fill('input[name="username"]', MOCK_UI_USERNAME)
        page.fill('input[name="password"]', MOCK_UI_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_selector('[data-testid="spatial-row-track"]', timeout=15_000)
        assert page.locator('[data-spatial-row="chat"]').count() == 1
    finally:
        context.close()

    # 4. Single-use desktop-bridge ticket authenticates once and rejects replay
    ticket_resp = httpx.post(
        f"{mock_gateway.base_url}/v1/ui/tickets",
        json={"next": "/ui#/board?surface=console"},
        headers={"Authorization": f"Bearer {MOCK_BRIDGE_TOKEN}"},
        timeout=5.0,
    )
    assert ticket_resp.status_code == 200
    launch_url = ticket_resp.json()["url"]

    ticket_ctx = browser.new_context(viewport={"width": 960, "height": 900})
    ticket_page = ticket_ctx.new_page()
    try:
        ticket_page.goto(launch_url, wait_until="domcontentloaded")
        ticket_page.wait_for_selector('[data-testid="spatial-row-track"]', timeout=15_000)
        assert ticket_page.locator('[data-surface="console"]').count() == 1
        assert ticket_page.locator('[data-spatial-row="board"]').count() == 1

        # Replay of consumed ticket fails closed (401 JSON for non-HTML Accept)
        replay = httpx.get(launch_url, headers={"Accept": "application/json"}, timeout=5.0)
        assert replay.status_code == 401
    finally:
        ticket_ctx.close()


def test_five_views_and_keyboard_navigation(authenticated_page: Any) -> None:
    page = authenticated_page

    # Exact 5-view bottom dock order: Chat (1) · Board (2) · PIM (3) · Sessions (4) · Host (5)
    dock_hrefs = page.eval_on_selector_all(
        'footer[aria-label="Global navigation dock"] nav a[href^="#/"]',
        "els => els.map(el => el.getAttribute('href'))",
    )
    assert dock_hrefs == ["#/chat", "#/board", "#/pim", "#/sessions", "#/host"]

    # Direct navigation across all 5 primary views via dock
    for view in ("chat", "board", "pim", "sessions", "host"):
        _navigate_view(page, view)
        active_row = page.locator(f'[data-row-view="{view}"]')
        assert active_row.get_attribute("aria-hidden") == "false"

    # F1–F5 everywhere (even while focused inside the Chat composer textarea!)
    composer = page.locator('textarea[placeholder*="Message principal-chat"]')
    _navigate_view(page, "chat")
    composer.click()
    for key, expected_view in (
        ("F2", "board"),
        ("F3", "pim"),
        ("F4", "sessions"),
        ("F5", "host"),
        ("F1", "chat"),
    ):
        page.keyboard.press(key)
        page.wait_for_selector(f'[data-spatial-row="{expected_view}"]', timeout=5_000)

    # Focus non-editable body so Alt+Shift+1..5 shortcuts dispatch cleanly
    page.locator("footer").click(position={"x": 4, "y": 4})
    expected_order = ("chat", "board", "pim", "sessions", "host")
    for idx, expected_view in enumerate(expected_order, start=1):
        page.keyboard.press(f"Alt+Shift+Digit{idx}")
        page.wait_for_selector(f'[data-spatial-row="{expected_view}"]', timeout=5_000)

    # Vertical spatial step via Alt+Shift+W / Alt+Shift+S
    before = page.locator("[data-spatial-row]").first.get_attribute("data-spatial-row")
    page.keyboard.press("Alt+Shift+KeyW")
    page.wait_for_timeout(80)
    after_up = page.locator("[data-spatial-row]").first.get_attribute("data-spatial-row")
    assert after_up != before

    # Half <-> Full mode toggle via Alt+Shift+F
    initial_mode = page.locator("[data-console-mode]").first.get_attribute("data-console-mode")
    page.keyboard.press("Alt+Shift+KeyF")
    expected_mode = "half" if initial_mode == "full" else "full"
    page.wait_for_selector(f'[data-console-mode="{expected_mode}"]', timeout=5_000)

    # Searchable /hotkeys modal (?) + layered Escape close
    page.keyboard.press("?")
    search = page.locator('[data-testid="hotkeys-search-input"]')
    search.wait_for(state="visible", timeout=5_000)
    search.fill("Half")
    assert page.locator('[data-testid="hotkeys-list"]').is_visible()
    page.keyboard.press("Escape")
    assert search.input_value() == ""
    page.keyboard.press("Escape")
    search.wait_for(state="hidden", timeout=5_000)


def test_chat_composer_send_and_slash_menu(
    authenticated_page: Any,
    mock_gateway: MockGatewayServer,
) -> None:
    page = authenticated_page
    _navigate_view(page, "chat")

    composer = page.locator('textarea[placeholder*="Message principal-chat"]')
    composer.wait_for(state="visible", timeout=5_000)

    # Slash-command autocomplete opens on '/'
    composer.click()
    composer.fill("/st")
    slash_menu = page.locator('[aria-label="Slash commands"]')
    slash_menu.wait_for(state="visible", timeout=5_000)
    assert "status" in (slash_menu.text_content() or "").lower()

    # Send a real chat turn and verify CSRF-authenticated POST + reply rendering
    composer.fill("Check E2E gateway pipeline")
    page.locator('button[aria-label="Send message"]').click()
    page.get_by_text("Mock reply received: Check E2E gateway pipeline").wait_for(
        state="visible", timeout=10_000
    )
    assert any(
        entry.get("endpoint") == "/ui/chat/turns"
        and entry.get("text") == "Check E2E gateway pipeline"
        for entry in mock_gateway.state.action_log
    )


def test_board_selection_inspector_and_actions(
    authenticated_page: Any,
    mock_gateway: MockGatewayServer,
) -> None:
    page = authenticated_page
    _navigate_view(page, "board")
    _set_console_mode(page, "full")

    page.locator('[data-testid="board-pipeline-queue"]').wait_for(state="visible", timeout=5_000)

    # Dedicated Parked queue (expanded) separated from Shipped queue (collapsed by default)
    parked_toggle = page.locator('[data-testid="board-parked-toggle"]')
    shipped_toggle = page.locator('[data-testid="board-shipped-toggle"]')
    assert parked_toggle.get_attribute("aria-expanded") == "true"
    assert shipped_toggle.get_attribute("aria-expanded") == "false"

    # Select seeded review card and verify inspector pane + pinned Lifecycle Header
    card_btn = page.get_by_text("Tighten OKLCH surface contrast in Half Console").first
    card_btn.click()
    inspector = page.locator('[data-testid="board-inspector-pane"]')
    inspector.wait_for(state="visible", timeout=5_000)
    assert "WK-0101" in (inspector.text_content() or "")
    lifecycle = page.locator('[data-testid="board-lifecycle-header"]')
    lifecycle.wait_for(state="visible", timeout=5_000)
    assert "In status:" in (lifecycle.text_content() or "")

    # Exactly 4 remembered subtabs: 1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity
    tabs = inspector.locator('[role="tablist"][aria-label="Card inspector tabs"] [role="tab"]')
    assert tabs.count() == 4
    tabs.nth(3).click()
    page.wait_for_selector('[data-testid="board-activity-tab"]', timeout=5_000)
    assert tabs.nth(3).get_attribute("aria-selected") == "true"

    # Expand Shipped queue and verify active-selection cue
    shipped_toggle.click()
    assert shipped_toggle.get_attribute("aria-expanded") == "true"
    page.get_by_text("Shipped baseline Playwright E2E harness").first.click()
    page.wait_for_timeout(120)
    assert (
        page.locator(
            '[data-board-card-id="WK-00000000-0000-7000-8000-000000000104"]'
        ).get_attribute("data-focus-halo-item")
        == "true"
    )

    # Trigger an authenticated Board action on WK-0102 (Approve Plan)
    page.get_by_text("Add unified preferences facade for Console and WebUI").first.click()
    page.wait_for_timeout(150)
    approve_btn = inspector.get_by_role("button", name="Approve Plan").first
    if approve_btn.count() > 0 and approve_btn.is_visible():
        approve_btn.click()
        page.wait_for_timeout(250)
        assert any(
            entry.get("action") == "board:approve-plan" for entry in mock_gateway.state.action_log
        )
    else:
        verify_btn = inspector.locator("button").filter(has_text="Verify").first
        verify_btn.click()
        page.wait_for_timeout(250)
        assert any(
            entry.get("action") == "board:verify-applicable"
            for entry in mock_gateway.state.action_log
        )


def test_sessions_roster_and_live_pane(
    authenticated_page: Any,
    mock_gateway: MockGatewayServer,
) -> None:
    page = authenticated_page
    _navigate_view(page, "sessions")
    _set_console_mode(page, "full")

    roster = page.locator('[data-testid="sessions-left-roster"]')
    roster.wait_for(state="visible", timeout=5_000)
    assert "mypai-gateway" in (roster.text_content() or "")
    assert "LifeOS Ops" in (roster.text_content() or "")

    # Open Live view for mypai-gateway and verify in-flight call visibility
    gw_live_btn = page.locator('button[aria-label="Live view mypai-gateway"]')
    gw_live_btn.click()
    page.locator('[data-testid="gateway-live-pane"]').wait_for(state="visible", timeout=5_000)
    assert "CL-gw-e2e-1" in (page.locator('[data-testid="gateway-live-pane"]').text_content() or "")

    # Open Live view for session:lifeos-ops
    live_btn = page.locator('button[aria-label="Live view session:lifeos-ops"]')
    live_btn.click()
    live_pane = page.locator('[data-testid="session-live-pane"]')
    live_pane.wait_for(state="visible", timeout=5_000)
    live_pane.get_by_text("board_list").wait_for(state="visible", timeout=5_000)

    # Inline steer dispatches authenticated POST /ui/sessions/steer
    steer_input = page.locator('input[aria-label*="Steer message"]')
    steer_input.wait_for(state="visible", timeout=5_000)
    steer_input.fill("Proceed with E2E verification")
    steer_input.press("Enter")
    page.wait_for_timeout(250)
    assert any(
        entry.get("target") == "session:lifeos-ops"
        and entry.get("message") == "Proceed with E2E verification"
        for entry in mock_gateway.state.steer_log
    )


def test_pim_biofeedback_host_and_preferences_contract(
    authenticated_page: Any,
    mock_gateway: MockGatewayServer,
) -> None:
    page = authenticated_page

    # PIM + BioFeedback view renders deterministic mail, agenda, and bio trend
    _navigate_view(page, "pim")
    page.locator('[data-testid="pim-bio-5050-view"]').wait_for(state="visible", timeout=5_000)
    pim_text = page.locator('[data-testid="pim-bio-5050-view"]').text_content() or ""
    assert "Milestone 23 Review Notes" in pim_text or "Architecture Sync" in pim_text

    # Host | Presence & Config split renders left Host pane (MPRIS+) and right Preferences pane
    _navigate_view(page, "host")
    _set_console_mode(page, "full")
    host_left = page.locator('[data-testid="host-left-pane"]')
    host_right = page.locator('[data-testid="host-presence-config-pane"]')
    host_left.wait_for(state="visible", timeout=5_000)
    host_right.wait_for(state="visible", timeout=5_000)
    assert page.locator('[data-testid="host-mpris-player-select"]').is_visible()
    dnd_btn = host_right.get_by_role("radio", name="DND").first
    if dnd_btn.count() > 0:
        dnd_btn.click()
        page.wait_for_timeout(200)
        assert mock_gateway.state.routing_mode == "dnd"

    # Toggle a consolidated preference via the Presence & Config UI (PATCH /ui/preferences)
    center_btn = host_right.locator('[data-pref-dock-position="center"]')
    center_btn.click()
    page.wait_for_timeout(200)
    assert mock_gateway.state.preferences["half_console_position"] == "center"

    # Verify /ui/preferences unified facade mock contract
    pref_result = page.evaluate(
        """async () => {
            const sess = await (await fetch('/ui/session', { credentials: 'include' })).json();
            const getRes = await (await fetch('/ui/preferences', { credentials: 'include' })).json();
            const patchRes = await (await fetch('/ui/preferences', {
                method: 'PATCH',
                credentials: 'include',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRF-Token': sess.csrf_token,
                },
                body: JSON.stringify({ font_scale: 110, half_console_position: 'left' }),
            })).json();
            return { getRes, patchRes };
        }"""
    )
    assert pref_result["getRes"]["ok"] is True
    assert pref_result["patchRes"]["preferences"]["font_scale"] == 110
    assert pref_result["patchRes"]["preferences"]["half_console_position"] == "left"


def test_axe_core_zero_critical_violations(
    playwright_browser: tuple[Any, str],
    mock_gateway: MockGatewayServer,
    axe_js_source: str,
) -> None:
    """Run axe-core across /ui/login and all 5 primary views in Light and Dark themes."""
    browser, _engine = playwright_browser
    # bypass_csp=True strictly for injecting local axe.min.js without relaxing production CSP
    context = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    page = context.new_page()
    try:
        # 1. Audit /ui/login
        page.goto(f"{mock_gateway.base_url}/ui/login", wait_until="domcontentloaded")
        page.add_script_tag(content=axe_js_source)
        login_res = page.evaluate(
            "async () => await window.axe.run(document, { runOnly: ['wcag2a', 'wcag2aa'] })"
        )
        login_critical = [v for v in login_res["violations"] if v.get("impact") == "critical"]
        assert not login_critical, (
            f"Critical axe violations on /ui/login: {json.dumps(login_critical, indent=2)}"
        )

        # Sign in to audit the 5 SPA views
        page.fill('input[name="username"]', MOCK_UI_USERNAME)
        page.fill('input[name="password"]', MOCK_UI_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_selector('[data-testid="spatial-row-track"]', timeout=15_000)
        page.add_script_tag(content=axe_js_source)

        for scheme in ("dark", "light"):
            _set_color_scheme(page, scheme)
            for view in ("chat", "board", "pim", "sessions", "host"):
                _navigate_view(page, view)
                page.wait_for_timeout(120)
                res = page.evaluate(
                    """async (rowView) => {
                        const target = document.querySelector(`[data-row-view="${rowView}"]`);
                        return await window.axe.run(target || document, {
                            runOnly: ['wcag2a', 'wcag2aa'],
                        });
                    }""",
                    view,
                )
                critical = [v for v in res["violations"] if v.get("impact") == "critical"]
                assert not critical, (
                    f"Critical axe violations in view={view} scheme={scheme}: "
                    f"{json.dumps(critical, indent=2)}"
                )
    finally:
        context.close()


def test_capture_half_and_full_theme_screenshots(
    authenticated_page: Any,
    screenshot_dir: Path,
) -> None:
    """Capture deterministic Half (960px) / Full (1440px) x Light / Dark visual baselines."""
    page = authenticated_page
    matrix = [
        ("half", 960, 900, "dark", "chat"),
        ("half", 960, 900, "light", "chat"),
        ("full", 1440, 900, "dark", "chat"),
        ("full", 1440, 900, "light", "chat"),
        ("half", 960, 900, "dark", "board"),
        ("full", 1440, 900, "dark", "board"),
        ("full", 1440, 900, "light", "board"),
        ("full", 1440, 900, "dark", "sessions"),
        ("full", 1440, 900, "dark", "host"),
    ]
    captured: list[Path] = []
    for mode, width, height, scheme, view in matrix:
        _set_viewport(page, width, height)
        _set_console_mode(page, mode)
        _set_color_scheme(page, scheme)
        _navigate_view(page, view)
        page.wait_for_timeout(180)
        out_path = screenshot_dir / f"{view}-{mode}-{scheme}.png"
        page.screenshot(path=str(out_path), full_page=False)
        assert out_path.is_file() and out_path.stat().st_size > 2_000
        captured.append(out_path)

    assert len(captured) == len(matrix)
