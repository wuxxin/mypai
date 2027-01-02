"""Pytest fixtures for Layer 2 Playwright WebUI E2E tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.webui.mock_gateway import (
    DEFAULT_WEB_DIST_DIR,
    MOCK_UI_PASSWORD,
    MOCK_UI_USERNAME,
    MockGatewayServer,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
E2E_WEBUI_DIR = Path(__file__).resolve().parent
AXE_MIN_JS = E2E_WEBUI_DIR / "node_modules" / "axe-core" / "axe.min.js"
SCREENSHOT_DIR = REPO_ROOT / "build" / "e2e" / "screenshots"


def _ensure_web_dist_built() -> Path:
    index_html = DEFAULT_WEB_DIST_DIR / "index.html"
    if index_html.is_file():
        return DEFAULT_WEB_DIST_DIR
    webui_dir = REPO_ROOT / "src" / "webui"
    bun = shutil.which("bun")
    if bun is None:
        pytest.fail("src/webui/dist is missing and `bun` is not available to build it")
    if not (webui_dir / "node_modules").is_dir():
        subprocess.run([bun, "install", "--frozen-lockfile"], cwd=webui_dir, check=True)
    subprocess.run([bun, "run", "build"], cwd=webui_dir, check=True)
    assert index_html.is_file(), "WebUI build did not produce src/webui/dist/index.html"
    return DEFAULT_WEB_DIST_DIR


def _ensure_axe_installed() -> Path:
    if AXE_MIN_JS.is_file():
        return AXE_MIN_JS
    bun = shutil.which("bun")
    if bun is not None:
        subprocess.run([bun, "install"], cwd=E2E_WEBUI_DIR, check=True)
    if not AXE_MIN_JS.is_file():
        pytest.fail(
            f"axe-core bundle missing at {AXE_MIN_JS}. Run `cd tests/e2e/webui && bun install`."
        )
    return AXE_MIN_JS


def _launch_playwright_browser(playwright_obj: Any) -> tuple[Any, str]:
    """Launch Playwright WebKit (preferred for WebKitGTK parity) with safe local Arch fallback.

    In CI, set ``MYPAI_E2E_BROWSER=webkit`` and ``MYPAI_E2E_REQUIRE_WEBKIT=1`` so WebKit is
    strictly required. Locally on Arch/Manjaro (where Playwright's Ubuntu WebKit build needs
    ``extra/libxml2-legacy`` for ``libxml2.so.2``), ``auto`` attempts WebKit first and cleanly
    falls back to Chromium with a clear diagnostic if ``libxml2.so.2`` is missing.
    """
    requested = (os.environ.get("MYPAI_E2E_BROWSER") or "auto").strip().lower()
    require_webkit = (os.environ.get("MYPAI_E2E_REQUIRE_WEBKIT") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    if requested in ("auto", "webkit"):
        try:
            browser = playwright_obj.webkit.launch(headless=True)
            return browser, "webkit"
        except Exception as exc:
            msg = str(exc)
            if requested == "webkit" or require_webkit:
                raise RuntimeError(
                    "Playwright WebKit failed to launch (MYPAI_E2E_REQUIRE_WEBKIT/webkit set). "
                    "On Ubuntu CI run `playwright install --with-deps webkit`; "
                    "on Arch Linux install `extra/libxml2-legacy` and run `playwright install webkit`.\n"
                    f"Original error: {msg}"
                ) from exc
            sys.stderr.write(
                "\n[web-e2e] NOTE: Playwright WebKit could not launch locally "
                "(on Arch/Manjaro install `sudo pacman -S libxml2-legacy` for WebKit libxml2.so.2). "
                "Falling back to Chromium for local Layer 2 verification.\n"
            )

    sys_chromium = shutil.which("chromium") or shutil.which("google-chrome")
    launch_kwargs: dict[str, Any] = {"headless": True}
    if sys_chromium:
        launch_kwargs["executable_path"] = sys_chromium
    try:
        browser = playwright_obj.chromium.launch(**launch_kwargs)
        return browser, "chromium"
    except Exception:
        # Retry with Playwright-managed chromium if system binary failed
        browser = playwright_obj.chromium.launch(headless=True)
        return browser, "chromium"


@pytest.fixture(scope="session")
def mock_gateway_server() -> Iterator[MockGatewayServer]:
    dist_dir = _ensure_web_dist_built()
    with MockGatewayServer(dist_dir=dist_dir) as srv:
        yield srv


@pytest.fixture()
def mock_gateway(mock_gateway_server: MockGatewayServer) -> MockGatewayServer:
    mock_gateway_server.state.reset()
    return mock_gateway_server


@pytest.fixture(scope="session")
def playwright_browser() -> Iterator[tuple[Any, str]]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        pytest.fail(
            f"python-playwright is required for Layer 2 E2E tests: {exc}. "
            "Install python-playwright (Arch) or `uv pip install playwright`."
        )
    with sync_playwright() as pw:
        browser, engine = _launch_playwright_browser(pw)
        try:
            yield browser, engine
        finally:
            browser.close()


@pytest.fixture(scope="session")
def axe_js_source() -> str:
    return _ensure_axe_installed().read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def screenshot_dir() -> Path:
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    return SCREENSHOT_DIR


@pytest.fixture()
def authenticated_page(
    playwright_browser: tuple[Any, str],
    mock_gateway: MockGatewayServer,
) -> Iterator[Any]:
    """Return an authenticated Playwright page loaded on the MyPAI SPA with strict CSP enabled."""
    browser, _engine = playwright_browser
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    page.goto(f"{mock_gateway.base_url}/ui/login", wait_until="domcontentloaded")
    page.fill('input[name="username"]', MOCK_UI_USERNAME)
    page.fill('input[name="password"]', MOCK_UI_PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_selector('[data-testid="spatial-row-track"]', timeout=15_000)

    try:
        yield page
        # Known pre-existing Svelte 5 proxy bug in BoardInspectorPane.svelte:408
        # (`structuredClone(card.stage_routes)` on a reactive $state proxy).
        # Wave 2 W2-A will replace it with `$state.snapshot(card.stage_routes)`.
        unexpected_errors = [err for err in page_errors if "structuredClone" not in err]
        assert not unexpected_errors, f"Unhandled page errors during E2E test: {unexpected_errors}"
    finally:
        context.close()
