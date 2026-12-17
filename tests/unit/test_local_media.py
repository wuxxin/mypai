"""Unit tests for `mypai.cli.local_media`, `bin/local-media`, and `LocalMediaClient` X-Client-Id."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli import local_media
from mypai.mcp.local_tools import LocalMediaClient

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_MEDIA_BIN = REPO_ROOT / "bin" / "local-media"


def _mock_async_client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_local_media_bin_help() -> None:
    res = subprocess.run(
        [sys.executable, str(LOCAL_MEDIA_BIN), "--help"], capture_output=True, text=True
    )
    assert res.returncode == 0
    for sub in ("transcribe", "speak", "embed", "image", "extract", "models"):
        assert sub in res.stdout


@pytest.mark.asyncio
async def test_local_media_client_sends_x_client_id_on_all_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio = tmp_path / "clip.wav"
    audio.write_bytes(b"RIFF....WAVEfmt ")
    seen_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.url.path, request.headers.get("x-client-id")))
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "hello", "language": "en"})
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=b"RIFF_FAKE_WAV")
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={"model": "qwen3-embedding", "data": [{"index": 0, "embedding": [0.1, 0.2]}]},
            )
        if request.url.path.endswith("/images/generations"):
            b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
            return httpx.Response(200, json={"data": [{"b64_json": b64}]})
        return httpx.Response(200, json={"data": [{"id": "kokoro"}]})

    # Default when MYPAI_ROUTER_CLIENT_ID unset -> "omp"
    monkeypatch.delenv("MYPAI_ROUTER_CLIENT_ID", raising=False)
    default_client = LocalMediaClient(
        base_url="http://mock:21080/v1",
        output_dir=tmp_path,
        http_client=_mock_async_client(handler),
    )
    assert default_client.client_id == "omp"
    await default_client.transcribe_audio(str(audio))
    await default_client.speak_text("hi")
    await default_client.embed_text("hi")
    await default_client.generate_image("cat")
    assert len(seen_headers) == 4
    assert all(cid == "omp" for _, cid in seen_headers)

    # Env override & explicit client_id override
    seen_headers.clear()
    monkeypatch.setenv("MYPAI_ROUTER_CLIENT_ID", "dagu")
    env_client = LocalMediaClient(
        base_url="http://mock:21080/v1",
        output_dir=tmp_path,
        http_client=_mock_async_client(handler),
    )
    assert env_client.client_id == "dagu"
    await env_client.embed_text("hi")
    assert seen_headers[-1][1] == "dagu"

    explicit_client = LocalMediaClient(
        base_url="http://mock:21080/v1",
        output_dir=tmp_path,
        http_client=_mock_async_client(handler),
        client_id="mypai",
    )
    await explicit_client.list_models()
    assert seen_headers[-1][1] == "mypai"


def test_local_media_cli_all_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"OggSfake")
    text_file = tmp_path / "script.txt"
    text_file.write_text("Speak from file", encoding="utf-8")
    doc = tmp_path / "memo.pdf"
    doc.write_bytes(b"%PDF-1.4\nhello")

    fake_xberg = tmp_path / "fake-xberg"
    fake_xberg.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({'result': {'content': '# Extracted Title', 'mime_type': 'application/pdf', 'tables': [], 'metadata': {}}}))\n",
        encoding="utf-8",
    )
    fake_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(fake_xberg))

    recorded: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(
            (
                request.url.path,
                request.headers.get("x-client-id"),
                request.headers.get("x-mypai-call-id"),
            )
        )
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx.Response(200, json={"text": "transcribed line", "language": "de"})
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=b"FAKE_OPUS")
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "model": "qwen3-embedding",
                    "data": [{"index": 0, "embedding": [0.25, 0.75]}],
                    "usage": {"prompt_tokens": 5},
                },
            )
        if request.url.path.endswith("/images/generations"):
            b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nIMG").decode("ascii")
            return httpx.Response(200, json={"data": [{"b64_json": b64}]})
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "whisper-1"}, {"id": "kokoro"}]})
        return httpx.Response(404)

    # 1. transcribe
    rc = local_media.main(
        [
            "--router-url",
            "http://mock:21080",
            "--client-id",
            "dagu",
            "transcribe",
            str(audio),
            "--language",
            "de",
        ],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == "transcribed line"
    assert recorded[-1][0] == "/v1/audio/transcriptions"
    assert recorded[-1][1] == "dagu"
    assert recorded[-1][2] is not None and recorded[-1][2].startswith("CL-")

    # 2. speak (-f + -o + --format)
    out_audio = tmp_path / "spoken.opus"
    rc = local_media.main(
        [
            "speak",
            "-f",
            str(text_file),
            "-o",
            str(out_audio),
            "--format",
            "opus",
            "--client-id",
            "dagu",
        ],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(out_audio.resolve())
    assert out_audio.read_bytes() == b"FAKE_OPUS"
    assert recorded[-1][1] == "dagu"

    # 3. embed (stdin '-' + --json)
    rc = local_media.main(
        ["embed", "-", "--json", "--client-id", "dagu"],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
        stdin_text="embed me",
    )
    assert rc == 0
    embed_out = json.loads(capsys.readouterr().out)
    assert embed_out["embeddings"] == [[0.25, 0.75]]
    assert embed_out["call_id"].startswith("CL-")

    # 4. image
    out_img = tmp_path / "diagram.png"
    rc = local_media.main(
        ["image", "isometric rack", "-o", str(out_img), "--size", "512x512"],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(out_img.resolve())
    assert out_img.read_bytes() == b"\x89PNG\r\n\x1a\nIMG"

    # 5. extract (uses xberg directly via LocalMediaClient.extract_document)
    rc = local_media.main(
        ["extract", str(doc), "--format", "markdown", "--ocr-lang", "deu+eng", "--json"],
        output_dir=tmp_path,
    )
    assert rc == 0
    ext_out = json.loads(capsys.readouterr().out)
    assert ext_out["text"] == "# Extracted Title"
    assert ext_out["call_id"].startswith("CL-")

    # 6. models
    rc = local_media.main(
        ["models"],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
    )
    assert rc == 0
    assert capsys.readouterr().out.strip().splitlines() == ["whisper-1", "kokoro"]
