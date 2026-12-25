"""Unit and contract tests for local-tools-mcp (RouterClient + logical model aliases + xberg)."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.mcp.local_tools import (
    QWEN3_EMBED_QUERY_PREFIX,
    LocalMediaClient,
    create_server,
)


def _mock_client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_list_tools_contract() -> None:
    server = create_server(base_url="http://mock:21080/v1")
    tools = await server.list_tools()
    names = {tool.name for tool in tools}
    assert names == {
        "list_media_models",
        "transcribe_audio",
        "speak_text",
        "embed_text",
        "generate_image",
        "extract_document",
    }


def test_router_url_normalization_ignores_obsolete_env_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Router base URL uses normalize_router_base_url (ignores LOCAL_ROUTER_URL / LLAMA_CPP_BASE_URL)."""
    monkeypatch.delenv("LOCAL_ROUTER_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("LOCAL_ROUTER_URL", "http://legacy:9999")
    monkeypatch.setenv("LLAMA_CPP_BASE_URL", "http://legacy:8888")

    client = LocalMediaClient(base_url="http://mock:21080")
    assert client.base_url == "http://mock:21080/v1"

    monkeypatch.setenv("LOCAL_ROUTER_BASE_URL", "http://custom:21080")
    client_env = LocalMediaClient()
    assert client_env.base_url == "http://custom:21080/v1"


@pytest.mark.asyncio
async def test_list_media_models() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "http://mock:21080/v1/models"
        seen_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            json={"data": [{"id": "stt"}, {"id": "tts"}, {"id": "embedding"}, {"id": "image"}]},
        )

    client = LocalMediaClient(
        base_url="http://mock:21080/v1",
        http_client=_mock_client(handler),
        client_id="test-client",
        call_id="CL-01",
    )
    res = await client.list_models()
    assert res["models"] == ["stt", "tts", "embedding", "image"]
    assert seen_headers.get("x-client-id") == "test-client"
    assert seen_headers.get("x-mypai-call-id") == "CL-01"


@pytest.mark.asyncio
async def test_transcribe_audio_success_and_validation(tmp_path: Path) -> None:
    sample = tmp_path / "note.wav"
    sample.write_bytes(b"RIFF....WAVEfmt ")

    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content.decode("latin1")
        return httpx.Response(200, json={"text": "hello world", "language": "en", "duration": 1.2})

    client = LocalMediaClient(base_url="http://mock:21080/v1", http_client=_mock_client(handler))
    res = await client.transcribe_audio(str(sample), language="en")
    assert res["text"] == "hello world"
    assert res["model"] == "stt"
    assert res["language"] == "en"
    assert captured["url"] == "http://mock:21080/v1/audio/transcriptions"
    assert "multipart/form-data" in captured["content_type"]
    assert 'name="model"\r\n\r\nstt' in captured["body"]

    with pytest.raises(ValueError, match="not found"):
        await client.transcribe_audio(str(tmp_path / "missing.wav"))

    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        await client.transcribe_audio(str(empty))


@pytest.mark.asyncio
async def test_speak_text_writes_file(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "tts"
        assert body["voice"] == "df_victoria"
        assert body["input"] == "Hallo Welt"
        return httpx.Response(200, content=b"FAKE_WAV_BYTES")

    client = LocalMediaClient(
        base_url="http://mock:21080/v1",
        output_dir=tmp_path,
        http_client=_mock_client(handler),
    )
    res = await client.speak_text("Hallo Welt", voice="df_victoria", response_format="wav")
    out = Path(res["output_path"])
    assert out.exists()
    assert out.read_bytes() == b"FAKE_WAV_BYTES"
    assert res["bytes"] == len(b"FAKE_WAV_BYTES")
    assert res["model"] == "tts"

    with pytest.raises(ValueError, match="Unsupported response_format"):
        await client.speak_text("test", response_format="exe")


@pytest.mark.asyncio
async def test_embed_text_with_query_prefix() -> None:
    seen_input: list[str] = []
    seen_model: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_model.append(body["model"])
        seen_input.extend(body["input"])
        return httpx.Response(
            200,
            json={
                "model": "embedding",
                "data": [
                    {"index": 1, "embedding": [0.3, 0.4]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ],
                "usage": {"total_tokens": 12},
            },
        )

    client = LocalMediaClient(base_url="http://mock:21080/v1", http_client=_mock_client(handler))
    res = await client.embed_text(["first", "second"], query_prefix=True)
    assert seen_model == ["embedding"]
    assert res["model"] == "embedding"
    assert res["count"] == 2
    assert res["dimensions"] == 2
    assert res["embeddings"] == [[0.1, 0.2], [0.3, 0.4]]
    assert seen_input == [f"{QWEN3_EMBED_QUERY_PREFIX}first", f"{QWEN3_EMBED_QUERY_PREFIX}second"]


@pytest.mark.asyncio
async def test_generate_image_decodes_b64_and_saves(tmp_path: Path) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nFAKE"
    encoded = base64.b64encode(png_bytes).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "image"
        assert body["response_format"] == "b64_json"
        return httpx.Response(200, json={"data": [{"b64_json": encoded}]})

    client = LocalMediaClient(
        base_url="http://mock:21080/v1",
        output_dir=tmp_path,
        http_client=_mock_client(handler),
    )
    explicit = tmp_path / "out" / "hero.png"
    res = await client.generate_image("minimalist diagram", output_path=str(explicit))
    assert res["model"] == "image"
    assert res["files"] == [str(explicit.resolve())]
    assert explicit.read_bytes() == png_bytes


@pytest.mark.asyncio
async def test_server_call_tool_roundtrip(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "embedding"
        return httpx.Response(
            200,
            json={"model": "embedding", "data": [{"index": 0, "embedding": [1.0, 2.0, 3.0]}]},
        )

    server = create_server(
        base_url="http://mock:21080/v1",
        output_dir=tmp_path,
        http_client=_mock_client(handler),
    )
    result = await server.call_tool("embed_text", {"texts": "hello"})
    assert result is not None


@pytest.mark.asyncio
async def test_extract_document_success_ocr_and_spill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = tmp_path / "sample.pdf"
    doc.write_bytes(b"%PDF-1.4\nfake pdf bytes")

    args_log = tmp_path / "args.json"
    fake_xberg = tmp_path / "fake-xberg"
    fake_xberg.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(args_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "print(json.dumps({\n"
        "    'result': {\n"
        "        'content': 'A' * 100,\n"
        "        'mime_type': 'application/pdf',\n"
        "        'metadata': {'pages': 2},\n"
        "        'tables': [{'rows': 3}],\n"
        "    },\n"
        "    'extraction_time_ms': 12.5,\n"
        "}))\n",
        encoding="utf-8",
    )
    fake_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(fake_xberg))

    client = LocalMediaClient(base_url="http://mock:21080/v1", output_dir=tmp_path / "out")

    res = await client.extract_document(str(doc), pdf_page_limit=5)
    assert res["mime_type"] == "application/pdf"
    assert res["text"] == "A" * 100
    assert res["total_chars"] == 100
    assert res["truncated"] is False
    assert res["output_path"] is None
    assert res["tables_count"] == 1
    assert res["metadata"] == {"pages": 2}
    cli_args = json.loads(args_log.read_text(encoding="utf-8"))
    assert "--ocr=false" in cli_args
    assert "--pdf-page-limit" in cli_args and "5" in cli_args
    assert "--no-config-discovery" in cli_args

    res_ocr = await client.extract_document(
        str(doc),
        ocr=True,
        force_ocr=True,
        ocr_language="deu+eng",
        max_chars=20,
    )
    assert res_ocr["truncated"] is True
    assert res_ocr["text"] == "A" * 20
    assert res_ocr["total_chars"] == 100
    assert res_ocr["output_path"] is not None
    spilled = Path(res_ocr["output_path"])
    assert spilled.is_file()
    assert spilled.read_text(encoding="utf-8") == "A" * 100
    ocr_args = json.loads(args_log.read_text(encoding="utf-8"))
    assert "--ocr=true" in ocr_args
    assert "--ocr-backend" in ocr_args and "tesseract" in ocr_args
    assert "--ocr-language" in ocr_args and "deu+eng" in ocr_args
    assert "--force-ocr=true" in ocr_args


@pytest.mark.asyncio
async def test_extract_document_validation_and_missing_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = LocalMediaClient(base_url="http://mock:21080/v1", output_dir=tmp_path)

    with pytest.raises(FileNotFoundError, match="not found"):
        await client.extract_document(str(tmp_path / "missing.pdf"))

    empty = tmp_path / "empty.pdf"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        await client.extract_document(str(empty))

    doc = tmp_path / "ok.pdf"
    doc.write_bytes(b"%PDF-1.4\nhello")
    with pytest.raises(ValueError, match="Unsupported content_format"):
        await client.extract_document(str(doc), content_format="exe")

    monkeypatch.setenv("XBERG_BIN", str(tmp_path / "does-not-exist"))
    with pytest.raises(FileNotFoundError, match="XBERG_BIN"):
        await client.extract_document(str(doc))

    assert not hasattr(LocalMediaClient, "_client")
    with pytest.raises(ValueError, match="Invalid ocr_language"):
        await client.extract_document(str(doc), ocr=True, ocr_language="eng;rm -rf /")
    with pytest.raises(ValueError, match="Invalid ocr_language"):
        await client.extract_document(str(doc), ocr=True, ocr_language="eng --evil")


@pytest.mark.asyncio
async def test_extract_document_error_paths_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """extract_document handles timeout, non-zero exit, invalid JSON, and cancellation."""
    doc = tmp_path / "sample.pdf"
    doc.write_bytes(b"%PDF-1.4\nbody")

    fail_xberg = tmp_path / "xberg-fail"
    fail_xberg.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit(2)\n",
        encoding="utf-8",
    )
    fail_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(fail_xberg))
    client = LocalMediaClient(base_url="http://mock:21080/v1", output_dir=tmp_path)
    with pytest.raises(RuntimeError, match="exited with code 2: boom"):
        await client.extract_document(str(doc))

    bad_json_xberg = tmp_path / "xberg-bad-json"
    bad_json_xberg.write_text(
        "#!/usr/bin/env python3\nprint('not-json')\n",
        encoding="utf-8",
    )
    bad_json_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(bad_json_xberg))
    with pytest.raises(RuntimeError, match="invalid JSON"):
        await client.extract_document(str(doc))

    slow_xberg = tmp_path / "xberg-slow"
    slow_xberg.write_text(
        "#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    slow_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(slow_xberg))
    fast_timeout_client = LocalMediaClient(
        base_url="http://mock:21080/v1", output_dir=tmp_path, timeout_seconds=0.15
    )
    with pytest.raises(RuntimeError, match="timed out"):
        await fast_timeout_client.extract_document(str(doc))

    pid_file = tmp_path / "slow.pid"
    cancel_xberg = tmp_path / "xberg-cancel"
    cancel_xberg.write_text(
        "#!/usr/bin/env python3\n"
        f"import os, pathlib, time\npathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    cancel_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(cancel_xberg))
    task = asyncio.create_task(client.extract_document(str(doc)))
    for _ in range(50):
        if pid_file.is_file():
            break
        await asyncio.sleep(0.02)
    assert pid_file.is_file()
    child_pid = int(pid_file.read_text(encoding="utf-8"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.asyncio
async def test_local_tools_schema_constraints_and_xberg_non_http_error(tmp_path: Path) -> None:
    """MCP schemas enforce Literal/Field bounds and extract_document uses non-HTTP error formatting."""
    from mcp.server.mcpserver.exceptions import ToolError

    server = create_server(base_url="http://mock:21080/v1", output_dir=tmp_path)
    tools = {t.name: t for t in await server.list_tools()}

    speak_props = tools["speak_text"].input_schema["properties"]
    assert set(speak_props["response_format"]["enum"]) == {
        "wav",
        "mp3",
        "opus",
        "flac",
        "aac",
        "pcm",
    }
    assert speak_props["speed"]["minimum"] == 0.25
    assert speak_props["speed"]["maximum"] == 4.0

    img_props = tools["generate_image"].input_schema["properties"]
    assert img_props["n"]["minimum"] == 1
    assert img_props["n"]["maximum"] == 4
    assert "pattern" in img_props["size"]

    doc_props = tools["extract_document"].input_schema["properties"]
    assert set(doc_props["content_format"]["enum"]) == {"markdown", "plain", "html", "djot"}
    assert doc_props["max_chars"]["minimum"] == 1
    page_limit_schema = doc_props["pdf_page_limit"]
    page_min = page_limit_schema.get("minimum") or next(
        (b.get("minimum") for b in page_limit_schema.get("anyOf", []) if "minimum" in b),
        None,
    )
    assert page_min == 1

    # Missing file error from extract_document uses clean non-HTTP xberg formatter
    with pytest.raises(ToolError) as excinfo:
        await server.call_tool(
            "extract_document", {"document_path": str(tmp_path / "does-not-exist.pdf")}
        )
    msg = str(excinfo.value)
    assert "extract_document (xberg)" in msg
    assert "local-router" not in msg
    assert "HTTP" not in msg
