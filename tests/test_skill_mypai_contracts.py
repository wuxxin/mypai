"""Offline contract regression tests keeping skill://mypai synced with live schemas.

Validates that ``skills/mypai/SKILL.md`` and ``skills/mypai/references/http-api.md``
stay aligned with:

1. Live Pydantic request schemas for Work Board, Sessions, Devices, Approvals, and Informs.
2. The unified ``board_create`` MCP tool signature and JSON input schema (guarding against
   the stale ``summary=`` regression).
3. The documented 1-shot ``curl`` payload for ``POST /v1/board/cards``.
4. Internal Markdown links, heading anchors, and MkDocs blank-line list rules under
   ``skills/mypai/``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import types
from pathlib import Path
from typing import Annotated, Any, Literal, Union, get_args, get_origin
from urllib.parse import unquote

import pytest
from pydantic import BaseModel, ValidationError

from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardMergeRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReorderRequest,
    BoardRequestChangesRequest,
)
from mypai.gateway.schemas import (
    ApprovalCreateRequest,
    DeviceActionRequest,
    InformCreateRequest,
    SessionSendRequest,
)
from mypai.mcp.unified import UnifiedGatewayClient, build_server

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "mypai"
SKILL_MD = SKILL_DIR / "SKILL.md"
HTTP_API_MD = SKILL_DIR / "references" / "http-api.md"

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"`[^`]+`")
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ATTR_ID_RE = re.compile(r"\s*\{#([A-Za-z0-9_.-]+)\}\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_TOP_LEVEL_LIST_RE = re.compile(r"^(?:[-*+]\s+|\d+\.\s+)")

_EXTERNAL_SCHEMES = (
    "http://",
    "https://",
    "mailto:",
    "tel:",
    "conversation://",
    "skill://",
    "data:",
    "file://",
)


def _literal_values(annotation: Any) -> tuple[str, ...]:
    """Extract all string Literal values from a field annotation (including Optional/Annotated)."""
    origin = get_origin(annotation)
    if origin is Literal:
        return tuple(str(arg) for arg in get_args(annotation))
    if origin is Annotated:
        args = get_args(annotation)
        return _literal_values(args[0]) if args else ()
    if origin in (Union, types.UnionType):
        values: list[str] = []
        for arg in get_args(annotation):
            if arg is type(None):
                continue
            values.extend(_literal_values(arg))
        return tuple(values)
    return ()


def _field_schema(model: type[BaseModel], field_name: str) -> dict[str, Any]:
    """Return the JSON schema dict for *field_name* on *model*."""
    schema = model.model_json_schema()
    props = schema.get("properties")
    assert isinstance(props, dict), f"{model.__name__} JSON schema missing properties"
    raw = props.get(field_name)
    assert isinstance(raw, dict), f"{model.__name__} missing field {field_name!r}"
    return raw


def _extract_section(text: str, heading: str) -> str:
    """Return the Markdown slice starting at *heading* up to the next heading of <= level."""
    lines = text.splitlines()
    start_idx: int | None = None
    heading_level = 0
    for idx, line in enumerate(lines):
        if line.strip() == heading.strip():
            start_idx = idx
            heading_level = len(line.lstrip()) - len(line.lstrip().lstrip("#"))
            break
    assert start_idx is not None, f"Missing heading {heading!r}"
    out: list[str] = [lines[start_idx]]
    for line in lines[start_idx + 1 :]:
        m = _HEADING_RE.match(line)
        if m and len(m.group(1)) <= heading_level:
            break
        out.append(line)
    return "\n".join(out)


def _extract_curl_json_for_endpoint(markdown: str, endpoint_url: str) -> dict[str, Any]:
    """Extract and parse the JSON `-d '{...}'` payload from a fenced bash curl example."""
    lines = markdown.splitlines()
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        fence_chars, info = m.group(1), m.group(2).strip().lower()
        fence_char = fence_chars[0]
        fence_len = len(fence_chars)
        i += 1
        body_lines: list[str] = []
        while i < len(lines):
            close_m = _FENCE_OPEN_RE.match(lines[i])
            if (
                close_m
                and close_m.group(1)[0] == fence_char
                and len(close_m.group(1)) >= fence_len
                and close_m.group(2).strip() == ""
            ):
                i += 1
                break
            body_lines.append(lines[i])
            i += 1
        block = "\n".join(body_lines)
        if info in ("bash", "sh", "shell") and endpoint_url in block:
            payload_m = re.search(r"-d\s+'(\{.*?\})'", block, re.DOTALL)
            assert payload_m is not None, f"No JSON -d payload found for {endpoint_url}"
            parsed = json.loads(payload_m.group(1))
            assert isinstance(parsed, dict), "curl JSON payload must decode to an object"
            return parsed
    raise AssertionError(f"No bash curl example found containing {endpoint_url!r}")


def _strip_fenced_code(text: str) -> list[tuple[int, str]]:
    """Return ``(1-based line, text)`` pairs outside fenced code blocks."""
    result: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for idx, line in enumerate(text.splitlines(), start=1):
        m = _FENCE_OPEN_RE.match(line)
        if not in_fence and m:
            in_fence = True
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            continue
        if in_fence:
            if (
                m
                and m.group(1)[0] == fence_char
                and len(m.group(1)) >= fence_len
                and m.group(2).strip() == ""
            ):
                in_fence = False
            continue
        result.append((idx, line))
    return result


def _slugify_heading(heading: str) -> str:
    """Slugify a Markdown heading matching Python-Markdown / MkDocs TOC rules."""
    text = _HTML_TAG_RE.sub("", heading)
    text = _INLINE_CODE_RE.sub(lambda m: m.group(0)[1:-1], text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = text.strip().lower()
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s]+", "-", text)
    text = re.sub(r"-{2,}", "-", text)
    return text.strip("-")


def _collect_heading_anchors(text: str) -> set[str]:
    """Collect valid MkDocs heading anchors from *text*."""
    anchors: set[str] = set()
    seen: dict[str, int] = {}
    for _, line in _strip_fenced_code(text):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        heading_text = m.group(2).strip()
        attr_m = _ATTR_ID_RE.search(heading_text)
        if attr_m:
            anchors.add(attr_m.group(1))
            heading_text = heading_text[: attr_m.start()].strip()
        slug = _slugify_heading(heading_text)
        if not slug:
            continue
        count = seen.get(slug, 0)
        if count == 0:
            anchors.add(slug)
        else:
            anchors.add(f"{slug}_{count}")
            anchors.add(f"{slug}-{count}")
        seen[slug] = count + 1
    return anchors


def test_board_create_mcp_signature_matches_schema_and_skill_docs() -> None:
    """Verify board_create MCP tool matches BoardCardCreateRequest and guards against summary=."""
    skill_text = SKILL_MD.read_text(encoding="utf-8")

    # Guard against stale board_create(..., summary=...) regression in SKILL.md.
    assert re.search(r"board_create\([^)]*\bsummary\s*=", skill_text) is None
    assert "board_create(title=..., description=...)" in skill_text

    # Compare UnifiedGatewayClient.board_create signature 1:1 with BoardCardCreateRequest fields.
    sig = inspect.signature(UnifiedGatewayClient.board_create)
    client_params = {name: param for name, param in sig.parameters.items() if name != "self"}
    schema_fields = BoardCardCreateRequest.model_fields
    assert set(client_params) == set(schema_fields)
    assert "summary" not in client_params
    assert "description" in client_params

    for field_name, field_info in schema_fields.items():
        param = client_params[field_name]
        if field_info.is_required():
            assert param.default is inspect.Parameter.empty, (
                f"board_create.{field_name} should be required"
            )
        elif field_name == "metadata":
            # Client accepts None and omits optional metadata; schema defaults to {}.
            assert param.default is None
        else:
            assert param.default == field_info.default, (
                f"board_create.{field_name} default {param.default!r} != {field_info.default!r}"
            )

    # Verify the live registered MCP tool input_schema offline via build_server().
    server = build_server(
        UnifiedGatewayClient(base_url="http://127.0.0.1:22085", bearer_token="test-token"),
        initial_capabilities={
            "role": "admin",
            "ephemeral": False,
            "tools": ["board_create"],
        },
    )
    tools = asyncio.run(server.list_tools())
    assert [t.name for t in tools] == ["board_create"]
    input_schema = tools[0].input_schema
    props = input_schema.get("properties")
    required = input_schema.get("required")
    assert isinstance(props, dict)
    assert isinstance(required, list)
    assert set(props) == set(schema_fields)
    assert "summary" not in props
    assert set(required) == {"title", "description"}

    # Verify SKILL.md documents exact fields, defaults, enums, contrasts, and board-stage note.
    for field_name in schema_fields:
        assert f"`{field_name}`" in skill_text, f"SKILL.md missing field `{field_name}`"
    for val in _literal_values(schema_fields["privacy_scope"].annotation):
        assert val in skill_text
    for val in _literal_values(schema_fields["risk_level"].annotation):
        assert val in skill_text
    for val in _literal_values(schema_fields["status"].annotation):
        assert val in skill_text
    for val in _literal_values(schema_fields["source"].annotation):
        assert val in skill_text

    assert "defaults to `private_required`" in skill_text
    assert 'privacy_scope="non_private"' in skill_text
    assert "principal_request_approval" in skill_text
    assert "0..10000" in skill_text
    assert "board-stage" in skill_text
    assert "POST /v1/board/cards" in skill_text


def test_http_api_work_board_quick_reference_and_1shot_curl() -> None:
    """Verify the 1-shot curl payload and BoardCardCreateRequest table in http-api.md."""
    api_text = HTTP_API_MD.read_text(encoding="utf-8")
    quick_ref = _extract_section(api_text, "#### Work Board Quick Reference")

    assert "POST http://127.0.0.1:22085/v1/board/cards" in quick_ref
    assert "MYPAI_GATEWAY_TOKEN" in quick_ref
    assert "Idempotency-Key" in quick_ref
    assert "board-stage" in quick_ref

    # Parse and validate the exact 1-shot curl JSON against the live Pydantic model.
    payload = _extract_curl_json_for_endpoint(quick_ref, "http://127.0.0.1:22085/v1/board/cards")
    card = BoardCardCreateRequest.model_validate(payload)
    assert card.title == payload["title"]
    assert card.description == payload["description"]
    assert card.privacy_scope == "non_private"
    assert card.risk_level in _literal_values(
        BoardCardCreateRequest.model_fields["risk_level"].annotation
    )
    assert card.status in _literal_values(BoardCardCreateRequest.model_fields["status"].annotation)
    assert card.source in _literal_values(BoardCardCreateRequest.model_fields["source"].annotation)

    # Every BoardCardCreateRequest field, default, enum, and range must be documented.
    for field_name, field_info in BoardCardCreateRequest.model_fields.items():
        assert f"`{field_name}`" in quick_ref, f"Quick Reference table missing `{field_name}`"
        for enum_val in _literal_values(field_info.annotation):
            assert enum_val in quick_ref, f"Quick Reference missing enum {enum_val!r}"

    priority_schema = _field_schema(BoardCardCreateRequest, "priority")
    assert priority_schema["minimum"] == 0
    assert priority_schema["maximum"] == 10000
    assert priority_schema["default"] == 100
    assert "0..10000" in quick_ref

    title_schema = _field_schema(BoardCardCreateRequest, "title")
    desc_schema = _field_schema(BoardCardCreateRequest, "description")
    assert title_schema["minLength"] == 1 and title_schema["maxLength"] == 240
    assert desc_schema["minLength"] == 1 and desc_schema["maxLength"] == 20000
    assert "1..240" in quick_ref
    assert "1..20000" in quick_ref

    # Confirm negative 422 invariants on BoardCardCreateRequest.
    with pytest.raises(ValidationError):
        BoardCardCreateRequest.model_validate({"title": "Card", "summary": "wrong key"})
    with pytest.raises(ValidationError):
        BoardCardCreateRequest.model_validate(
            {"title": "Card", "description": "Body", "risk_level": "medium"}
        )
    with pytest.raises(ValidationError):
        BoardCardCreateRequest.model_validate(
            {"title": "Card", "description": "Body", "risk_level": "normal"}
        )


def test_http_api_work_board_mutations_match_schemas() -> None:
    """Verify Work Board mutation contracts in http-api.md match live Pydantic models."""
    api_text = HTTP_API_MD.read_text(encoding="utf-8")
    mutations = _extract_section(api_text, "#### Work Board Mutations (422-Prone Contracts)")

    # BoardCardPatchRequest
    for field_name in BoardCardPatchRequest.model_fields:
        assert f"`{field_name}`" in mutations

    # BoardPromoteRequest
    assert set(BoardPromoteRequest.model_fields) == {
        "privacy_scope",
        "stage_routes",
        "priority",
        "confirm_downgrade",
    }
    assert BoardPromoteRequest.model_fields["confirm_downgrade"].default is False
    for field_name in BoardPromoteRequest.model_fields:
        assert f"`{field_name}`" in mutations
    BoardPromoteRequest.model_validate({})

    # BoardRequestChangesRequest
    assert BoardRequestChangesRequest.model_fields["feedback"].is_required()
    kind_vals = _literal_values(BoardRequestChangesRequest.model_fields["kind"].annotation)
    assert set(kind_vals) == {"adjust", "extend", "replan"}
    assert BoardRequestChangesRequest.model_fields["kind"].default == "adjust"
    for field_name in BoardRequestChangesRequest.model_fields:
        assert f"`{field_name}`" in mutations
    for val in kind_vals:
        assert val in mutations
    with pytest.raises(ValidationError):
        BoardRequestChangesRequest.model_validate({"feedback": "   "})
    with pytest.raises(ValidationError):
        BoardRequestChangesRequest.model_validate({"feedback": "Fix it", "kind": "rewrite"})

    # BoardParkRequest
    reason_vals = _literal_values(BoardParkRequest.model_fields["reason"].annotation)
    assert set(reason_vals) == {"someday", "blocked", "paused-in-review", "obsolete"}
    assert BoardParkRequest.model_fields["reason"].default == "someday"
    for field_name in BoardParkRequest.model_fields:
        assert f"`{field_name}`" in mutations
    for val in reason_vals:
        assert val in mutations
    BoardParkRequest.model_validate({})
    with pytest.raises(ValidationError):
        BoardParkRequest.model_validate({"reason": "later"})

    # BoardPrivacyScopeUpdateRequest
    assert BoardPrivacyScopeUpdateRequest.model_fields["privacy_scope"].is_required()
    assert BoardPrivacyScopeUpdateRequest.model_fields["confirm_downgrade"].default is False
    for field_name in BoardPrivacyScopeUpdateRequest.model_fields:
        assert f"`{field_name}`" in mutations

    # BoardMergeRequest
    assert BoardMergeRequest.model_fields["source_id"].is_required()
    assert "`source_id`" in mutations
    with pytest.raises(ValidationError):
        BoardMergeRequest.model_validate({"source_id": "  "})

    # BoardReorderRequest
    assert BoardReorderRequest.model_fields["ordered_ids"].is_required()
    ordered_schema = _field_schema(BoardReorderRequest, "ordered_ids")
    assert ordered_schema["minItems"] == 1
    assert ordered_schema["maxItems"] == 200
    assert "`ordered_ids`" in mutations
    with pytest.raises(ValidationError):
        BoardReorderRequest.model_validate({"ordered_ids": []})


def test_http_api_sessions_devices_approvals_informs_match_schemas() -> None:
    """Verify Sessions, Devices, Approvals, and Informs schemas stay synced with http-api.md."""
    api_text = HTTP_API_MD.read_text(encoding="utf-8")

    # SessionSendRequest (/v1/sessions/{name}/send vs /v1/peers/send timeout_s)
    assert SessionSendRequest.model_fields["message"].is_required()
    session_modes = _literal_values(SessionSendRequest.model_fields["mode"].annotation)
    assert set(session_modes) == {"prompt", "steer", "follow_up"}
    assert SessionSendRequest.model_fields["wait_reply"].default is True
    timeout_schema = _field_schema(SessionSendRequest, "timeout_seconds")
    assert timeout_schema["minimum"] == 5
    assert timeout_schema["maximum"] == 1800
    assert timeout_schema["default"] == 120
    for token in (
        "`message`",
        "`mode`",
        "`wait_reply`",
        "`timeout_seconds`",
        "`timeout_s`",
        "`sender`",
        "`principal:`",
        "5..1800",
        "/v1/peers/send",
    ):
        assert token in api_text, f"http-api.md missing session send contract token {token!r}"
    for mode_val in session_modes:
        assert mode_val in api_text

    # DeviceActionRequest (/v1/devices/{device_id}/action)
    device_actions = _literal_values(DeviceActionRequest.model_fields["action"].annotation)
    assert set(device_actions) == {
        "ping",
        "ring",
        "share_url",
        "share_text",
        "share_file",
        "media_pause",
    }
    for action_val in device_actions:
        assert action_val in api_text
    for field_name in ("url", "text", "file_path", "attachment_id"):
        assert field_name in DeviceActionRequest.model_fields
        assert f"`{field_name}`" in api_text
    with pytest.raises(ValidationError):
        DeviceActionRequest.model_validate({"action": "share_url"})
    with pytest.raises(ValidationError):
        DeviceActionRequest.model_validate({"action": "share_text", "text": "   "})
    with pytest.raises(ValidationError):
        DeviceActionRequest.model_validate({"action": "share_file"})

    # ApprovalCreateRequest (/v1/approvals)
    assert ApprovalCreateRequest.model_fields["title"].is_required()
    assert ApprovalCreateRequest.model_fields["summary"].is_required()
    approval_risks = _literal_values(ApprovalCreateRequest.model_fields["risk"].annotation)
    assert set(approval_risks) == {"normal", "high"}
    assert ApprovalCreateRequest.model_fields["risk"].default == "normal"
    for val in approval_risks:
        assert val in api_text
    with pytest.raises(ValidationError):
        ApprovalCreateRequest.model_validate(
            {"title": "Deploy", "summary": "Release", "risk": "low"}
        )

    # InformCreateRequest (/v1/informs)
    inform_tiers = _literal_values(InformCreateRequest.model_fields["tier"].annotation)
    inform_urgencies = _literal_values(InformCreateRequest.model_fields["urgency"].annotation)
    inform_modes = _literal_values(InformCreateRequest.model_fields["interaction_mode"].annotation)
    assert set(inform_tiers) == {"work_complete", "alert", "info"}
    assert set(inform_urgencies) == {"low", "normal", "urgent"}
    assert set(inform_modes) == {"none", "confirm", "reactions"}
    for token in (
        "`body`",
        "`voice_text`",
        "`attachments`",
        "`ui_surface`",
        "`tier`",
        "`urgency`",
        "`interaction_mode`",
        "`reaction_actions`",
    ):
        assert token in api_text, f"http-api.md missing inform contract token {token!r}"
    for val in (*inform_tiers, *inform_urgencies, *inform_modes):
        assert val in api_text
    with pytest.raises(ValidationError):
        InformCreateRequest.model_validate({"title": "Title alone is invalid"})
    with pytest.raises(ValidationError):
        InformCreateRequest.model_validate({"body": "Pick one", "interaction_mode": "reactions"})


def test_skill_mypai_internal_links_and_mkdocs_lists() -> None:
    """Verify internal Markdown links/anchors and MkDocs blank-line list rules in skills/mypai/."""
    md_files = sorted(SKILL_DIR.rglob("*.md"))
    assert SKILL_MD in md_files
    assert HTTP_API_MD in md_files

    anchor_cache: dict[Path, set[str]] = {}
    link_failures: list[str] = []
    list_failures: list[str] = []

    for path in md_files:
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT)
        non_fenced = _strip_fenced_code(text)

        # 1. Validate relative links and heading anchors.
        for line_no, line in non_fenced:
            cleaned = _INLINE_CODE_RE.sub("", line)
            for match in _LINK_RE.finditer(cleaned):
                raw = match.group(1).strip()
                if raw.startswith("<") and ">" in raw:
                    target = raw[1 : raw.index(">")].strip()
                else:
                    target = raw.split()[0] if raw else ""
                if not target or target.lower().startswith(_EXTERNAL_SCHEMES):
                    continue
                decoded = unquote(target)
                file_part, sep, anchor = decoded.partition("#")
                target_file = path if not file_part else (path.parent / file_part).resolve()
                if not target_file.exists():
                    link_failures.append(f"{rel}:{line_no}: broken link {target!r}")
                    continue
                if sep and anchor and target_file.is_file() and target_file.suffix == ".md":
                    if target_file not in anchor_cache:
                        anchor_cache[target_file] = _collect_heading_anchors(
                            target_file.read_text(encoding="utf-8")
                        )
                    if anchor not in anchor_cache[target_file]:
                        link_failures.append(
                            f"{rel}:{line_no}: broken anchor {target!r} in {target_file.name}"
                        )

        # 2. Enforce MkDocs rule: blank line between prose ending with ':' and a top-level list.
        prev_line_no = 0
        prev_line = ""
        for line_no, line in non_fenced:
            if (
                prev_line_no == line_no - 1
                and prev_line.rstrip().endswith(":")
                and not _TOP_LEVEL_LIST_RE.match(prev_line.lstrip())
                and _TOP_LEVEL_LIST_RE.match(line)
            ):
                list_failures.append(
                    f"{rel}:{line_no}: top-level list immediately follows ':' without blank line"
                )
            prev_line_no = line_no
            prev_line = line

    assert not link_failures, "Broken links under skills/mypai/:\n" + "\n".join(link_failures)
    assert not list_failures, "MkDocs list spacing violations:\n" + "\n".join(list_failures)
