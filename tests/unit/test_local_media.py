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
from mypai.media_client import LocalMediaClient

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_MEDIA_BIN = REPO_ROOT / "bin" / "local-media"


def _mock_async_client(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_local_media_bin_help() -> None:
    res = subprocess.run(
        [sys.executable, str(LOCAL_MEDIA_BIN), "--help"], capture_output=True, text=True
    )
    assert res.returncode == 0
    for sub in (
        "transcribe",
        "dictate",
        "briefing",
        "speak",
        "embed",
        "image",
        "extract",
        "models",
    ):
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


def test_local_media_dictate_file_and_stdin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    audio = tmp_path / "dict.wav"
    audio.write_bytes(b"RIFF....WAVEfmt ")
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "path": request.url.path,
                "client_id": request.headers.get("x-client-id"),
                "body": request.content,
            }
        )
        if request.url.path.endswith("/audio/dictations"):
            return httpx.Response(
                200,
                json={
                    "raw_text": "uh hello my pai",
                    "text": "Hello MyPAI.",
                    "language": "en",
                    "duration_s": 1.2,
                    "stt_ms": 45,
                    "cleanup_ms": 80,
                    "model_stt": "parakeet-tdt-0.6b-v3",
                    "model_cleanup": "nanbeige4.3-3b",
                },
            )
        return httpx.Response(404)

    # 1. File input (plain output)
    rc = local_media.main(
        [
            "dictate",
            str(audio),
            "--language",
            "en",
            "--style",
            "clean",
            "--vocabulary",
            "MyPAI",
            "--client-id",
            "omp",
        ],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == "Hello MyPAI."
    assert seen[-1]["path"] == "/v1/audio/dictations"
    assert b"MyPAI" in seen[-1]["body"]

    # 2. Stdin '-' input with --json
    rc = local_media.main(
        ["dictate", "-", "--language", "de", "--style", "notes", "--json"],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
        stdin_bytes=b"RIFF....WAVEfmt ",
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["text"] == "Hello MyPAI."
    assert payload["raw_text"] == "uh hello my pai"
    assert payload["audio_path"] == "-"
    assert payload["call_id"].startswith("CL-")


def test_local_media_briefing_solo_and_dialogue_and_dag_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    chat_requests: list[dict[str, Any]] = []
    tts_requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content.decode("utf-8"))
            chat_requests.append(body)
            is_dialogue = "[voice:" in body["messages"][0]["content"]
            content = (
                "[voice:df_victoria] Guten Morgen! [pause:350ms] [voice:dm_martin] Alles bereit."
                if is_dialogue
                else "<think>plan</think>Good morning. All systems are healthy."
            )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": content}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 15},
                },
            )
        if request.url.path.endswith("/audio/speech"):
            body = json.loads(request.content.decode("utf-8"))
            tts_requests.append(body)
            return httpx.Response(200, content=b"ID3_FAKE_BRIEFING_AUDIO")
        return httpx.Response(404)

    # 1. Solo EN briefing from markdown file
    md_file = tmp_path / "digest.md"
    md_file.write_text("# Morning Digest\n- All tests pass.\n", encoding="utf-8")
    out_mp3 = tmp_path / "morning.mp3"
    rc = local_media.main(
        [
            "briefing",
            "-f",
            str(md_file),
            "--lang",
            "en",
            "--style",
            "solo",
            "--format",
            "mp3",
            "-o",
            str(out_mp3),
        ],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(out_mp3.resolve())
    assert out_mp3.read_bytes() == b"ID3_FAKE_BRIEFING_AUDIO"
    assert chat_requests[-1]["model"] == "chat"
    assert chat_requests[-1]["max_tokens"] == 2048
    assert chat_requests[-1]["chat_template_kwargs"]["enable_thinking"] is False
    assert tts_requests[-1]["model"] == "tts"
    assert tts_requests[-1]["voice"] == "af_heart"
    assert tts_requests[-1]["response_format"] == "mp3"
    assert "<think>" not in tts_requests[-1]["input"]

    # 2. Dialogue DE briefing from stdin with --voices & --json
    out_opus = tmp_path / "briefing_de.opus"
    rc = local_media.main(
        [
            "briefing",
            "-",
            "--lang",
            "de",
            "--style",
            "dialogue",
            "--voices",
            "df_victoria,dm_martin",
            "--format",
            "opus",
            "-o",
            str(out_opus),
            "--json",
        ],
        http_client=_mock_async_client(handler),
        output_dir=tmp_path,
        stdin_text="Für heute stehen zwei wichtige Aufgaben an.",
    )
    assert rc == 0
    res_json = json.loads(capsys.readouterr().out)
    assert res_json["output_path"] == str(out_opus.resolve())
    assert res_json["language"] == "de"
    assert res_json["style"] == "dialogue"
    assert res_json["voices"] == ["df_victoria", "dm_martin"]
    assert res_json["response_format"] == "opus"
    assert "[voice:df_victoria]" in res_json["script"]
    assert "[voice:dm_martin]" in res_json["script"]
    assert tts_requests[-1]["voice"] == "df_victoria"
    assert tts_requests[-1]["language"] == "de"
    assert tts_requests[-1]["response_format"] == "opus"

    # 3. Verify Dagu multimodal-ingest.yaml wires MODE=briefing / SPEAK=true to local-media briefing (zero podcastfy)
    dag_text = (REPO_ROOT / "config" / "workflows" / "dags" / "multimodal-ingest.yaml").read_text(
        encoding="utf-8"
    )
    assert "local-media briefing" in dag_text
    assert 'MODE}" = "briefing"' in dag_text
    assert 'SPEAK}" = "true"' in dag_text
    assert "podcastfy" not in dag_text.lower()


def test_local_media_logical_model_defaults_and_externalized_briefing_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = local_media.build_parser()
    assert parser.parse_args(["transcribe", "a.wav"]).model == "stt"
    assert parser.parse_args(["dictate", "a.wav"]).model == "stt"
    assert parser.parse_args(["speak", "hi"]).model == "tts"
    assert parser.parse_args(["briefing", "hi"]).model == "chat"
    assert parser.parse_args(["briefing", "hi"]).tts_model == "tts"
    assert parser.parse_args(["embed", "hi"]).model == "embedding"
    assert parser.parse_args(["image", "cat"]).model == "image"

    # Externalized media-briefing.md is loaded fail-closed from MYPAI_PROMPTS_DIR
    custom_prompts = tmp_path / "prompts"
    custom_prompts.mkdir()
    (custom_prompts / "media-briefing.md").write_text(
        "CUSTOM_MARKER {{role_line}} in {{language_label}}.\n{{mode_rules}}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(custom_prompts))
    msgs = local_media._build_briefing_messages(
        "hello", lang="en", style="solo", voices=["af_heart"]
    )
    assert msgs[0]["content"].startswith("CUSTOM_MARKER ")

    (custom_prompts / "media-briefing.md").unlink()
    with pytest.raises(FileNotFoundError, match="media-briefing.md"):
        local_media._build_briefing_messages("hello", lang="en", style="solo", voices=["af_heart"])
