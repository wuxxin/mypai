"""Phase 19 Track T2 unit & security tests for dev-only mypai-ui-reviewer MCP App plugin."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PLUGIN_ROOT = REPO_ROOT / "gemini" / "config" / "plugins" / "mypai-ui-reviewer"


def _load_server_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "mypai_ui_reviewer_server",
        PLUGIN_ROOT / "server.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_sample_png(
    width: int = 240, height: int = 160, color: tuple[int, int, int, int] = (20, 30, 50, 255)
) -> bytes:
    img = Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_plugin_layout_manifests_security_invariants_and_bundled_html() -> None:
    plugin_json = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert plugin_json["name"] == "mypai-ui-reviewer"
    assert plugin_json["description"]

    mcp_cfg = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
    servers = mcp_cfg["mcpServers"]
    assert "reviewer" in servers
    assert servers["reviewer"]["command"] == "${PLUGIN_ROOT}/bin/mypai-ui-reviewer"

    launcher = PLUGIN_ROOT / "bin" / "mypai-ui-reviewer"
    assert launcher.is_file()
    assert os.access(launcher, os.X_OK)

    html_path = PLUGIN_ROOT / "assets" / "app.html"
    assert html_path.is_file()
    html = html_path.read_text(encoding="utf-8")
    assert len(html.encode("utf-8")) < 10 * 1024 * 1024
    # Security invariants: zero iframe embedding of :22085/ui, uses native browserView toggle
    assert "<iframe" not in html.lower()
    assert "com.google.antigravity/toggle-aux-pane" in html
    assert "browserView" in html
    assert "updateModelContext" in html
    assert "sendMessage" in html
    assert 'data-theme="dark"' in html
    assert '[data-theme="light"]' in html


@pytest.mark.asyncio
async def test_mcp_app_metadata_zero_frame_domains_and_tool_visibility(tmp_path: Path) -> None:
    mod = _load_server_module()
    store = mod.ReviewDraftStore(tmp_path / "ui-reviewer")
    server = mod.create_reviewer_server(store=store)

    # 1. UI resource MIME & zero frameDomains CSP invariant
    resources = await server.list_resources()
    ui_res = next(r for r in resources if str(r.uri) == mod.APP_URI)
    assert ui_res.mime_type == "text/html;profile=mcp-app"
    ui_meta = (ui_res.meta or {}).get("ui", {})
    assert "frameDomains" not in (ui_meta.get("csp") or {})
    assert ui_meta.get("prefersBorder") is False

    read_html = await server.read_resource(mod.APP_URI)
    assert len(read_html) == 1
    assert read_html[0].mime_type == "text/html;profile=mcp-app"
    assert "MyPAI UI Reviewer" in read_html[0].content

    # 2. Entrypoint tool & app-only visibility
    tools = await server.list_tools()
    by_name = {t.name: t for t in tools}

    open_tool = by_name["open_ui_reviewer"]
    assert open_tool.meta is not None
    assert open_tool.meta["ui"]["resourceUri"] == mod.APP_URI
    entrypoints = open_tool.meta["com.google.antigravity/ui"]["entrypoints"]
    assert entrypoints == [
        {
            "type": "aux_pane",
            "title": "MyPAI UI Reviewer",
            "hideFloatingComposer": True,
        }
    ]

    expected_app_only = {
        "list_wishes",
        "get_wish_image",
        "save_annotations",
        "add_wish_from_drop",
        "delete_wish",
        "clear_resolved_wishes",
        "mark_wishes_sent",
        "promote_to_board",
    }
    assert expected_app_only.issubset(by_name.keys())
    for tool_name in expected_app_only:
        assert by_name[tool_name].meta == {"ui": {"visibility": ["app"]}}


@pytest.mark.asyncio
async def test_mcp_app_end_to_end_drop_annotate_flatten_flush_promote_and_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_server_module()
    store = mod.ReviewDraftStore(tmp_path / "ui-reviewer")
    server = mod.create_reviewer_server(
        store=store,
        gateway_url="http://gateway.local",
        bearer_token="test-tok",
    )

    # 1. Entrypoint called with {} returns clean default state
    init_res = await server.call_tool("open_ui_reviewer", {})
    assert init_res.is_error is False
    assert init_res.structured_content["items"] == []
    assert init_res.structured_content["open_count"] == 0

    # 2. Add wish via drop/paste PNG
    raw_png = _make_sample_png(240, 160)
    data_url = "data:image/png;base64," + base64.b64encode(raw_png).decode("ascii")
    drop_res = await server.call_tool(
        "add_wish_from_drop",
        {
            "title": "Tighten KPI card spacing",
            "note": "Add 12px gap on desktop width.",
            "surface": "webui",
            "route": "#/sessions",
            "theme": "dark",
            "image_base64": data_url,
        },
    )
    assert drop_res.is_error is False
    wish_id = drop_res.structured_content["item"]["id"]
    assert wish_id.startswith("WK-")

    # 3. Private LifeOS path cues rejected
    with pytest.raises(Exception, match="private LifeOS"):
        await server.call_tool(
            "add_wish_from_drop",
            {"title": "Leak ~/agent-private/lifeos/USER/STATE/current.json"},
        )

    # 4. get_wish_image returns base64 PNG data URL
    img_res = await server.call_tool("get_wish_image", {"wish_id": wish_id, "annotated": False})
    assert img_res.structured_content["has_image"] is True
    assert img_res.structured_content["width"] == 240
    assert img_res.structured_content["height"] == 160
    assert img_res.structured_content["data_url"].startswith("data:image/png;base64,")

    # 5. save_annotations persists rect + arrow callouts and bakes flattened PNG inside queue root
    ann_res = await server.call_tool(
        "save_annotations",
        {
            "wish_id": wish_id,
            "annotations": [
                {"kind": "rect", "x": 0.1, "y": 0.2, "w": 0.5, "h": 0.4, "label": "KPI row gap"},
                {
                    "kind": "arrow",
                    "x": 0.7,
                    "y": 0.15,
                    "w": -0.15,
                    "h": 0.1,
                    "label": "Align toggle",
                },
            ],
            "note": "Updated note with 2 callouts",
        },
    )
    assert ann_res.is_error is False
    ann_path = Path(ann_res.structured_content["item"]["annotated_path"])
    assert ann_path.is_file()
    assert ann_path.resolve().is_relative_to(store.root.resolve())
    assert stat.S_IMODE(os.stat(ann_path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(ann_path.parent).st_mode) == 0o700

    # Verify flattened PNG actually differs from original plain PNG (callouts baked in!)
    assert ann_path.read_bytes() != raw_png

    # Verify resource template serves the annotated PNG bytes
    png_res = await server.read_resource(f"ui://mypai-ui-reviewer/wishes/{wish_id}/annotated.png")
    assert len(png_res) == 1
    assert png_res[0].mime_type == "image/png"
    assert png_res[0].content.startswith(b"\x89PNG\r\n\x1a\n")

    # 6. mark_wishes_sent builds Markdown + labelled context pills + resource_link and marks sent
    flush_res = await server.call_tool(
        "mark_wishes_sent",
        {"wish_ids": [wish_id], "mark_sent": True, "render_annotated": True},
    )
    sc = flush_res.structured_content
    assert "Tighten KPI card spacing" in sc["markdown"]
    assert "KPI row gap" in sc["markdown"]
    assert "Align toggle" in sc["markdown"]
    assert sc["pills"][0]["type"] == "text"
    assert sc["pills"][0]["_meta"]["com.google.antigravity/ui"]["label"] == "UI Wishes (1)"
    assert sc["pills"][1]["type"] == "resource_link"
    assert sc["pills"][1]["uri"] == f"ui://mypai-ui-reviewer/wishes/{wish_id}/annotated.png"
    assert store.get_item(wish_id).status == "sent"

    # 7. promote_to_board creates non_private Work Board idea and stamps board_card_id
    posted_cards: list[dict[str, Any]] = []

    def _fake_gateway(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        posted_cards.append(body)
        return httpx.Response(201, json={"ok": True, "card": {"id": "WK-0199idea1"}})

    orig_client = httpx.Client

    def _patched_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(_fake_gateway)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(mod.httpx, "Client", _patched_client)
    promo_res = await server.call_tool("promote_to_board", {"wish_id": wish_id})
    assert promo_res.structured_content["board_card_id"] == "WK-0199idea1"
    assert posted_cards[0]["privacy_scope"] == "non_private"
    assert posted_cards[0]["status"] == "ideas"
    assert posted_cards[0]["metadata"]["origin"] == "ui_wish"
    assert posted_cards[0]["metadata"]["source"] == "ui_wish"
    assert store.get_item(wish_id).status == "promoted"

    # 8. delete_wish cleans up both original image and flattened annotated PNG
    del_res = await server.call_tool("delete_wish", {"wish_id": wish_id})
    assert del_res.structured_content["deleted_id"] == wish_id
    assert not ann_path.exists()
    assert store.list_items() == []


def test_render_annotated_png_rejects_symlink_escape(tmp_path: Path) -> None:
    mod = _load_server_module()
    store = mod.ReviewDraftStore(tmp_path / "ui-reviewer")
    item = store.add_item(
        title="Symlink guard test",
        image_bytes=_make_sample_png(),
        annotations=[mod.ReviewAnnotation(kind="rect", x=0.1, y=0.1, w=0.3, h=0.3, label="box")],
    )
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"original")
    ann_dir = store.root / "annotated"
    ann_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, ann_dir / f"{item.id}.png")

    with pytest.raises(ValueError, match="symlink|escapes"):
        mod.render_annotated_png(store, item)
    assert outside.read_bytes() == b"original"
