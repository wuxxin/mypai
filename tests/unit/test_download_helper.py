"""Offline unit tests for mypai.inference.download_helper (`active-models`)."""

from __future__ import annotations

import email.message
import hashlib
import io
import json
import os
import subprocess
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import yaml

from mypai.inference.download_helper import (
    ModelArtifact,
    compute_sha256,
    discover_active_models,
    download_artifact,
    inspect_artifact_status,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_MANIFEST = REPO_ROOT / "local-inference.yml"
CANONICAL_ROUTER = REPO_ROOT / "config" / "inference" / "router.yml"
CANONICAL_STRATA = REPO_ROOT / "config" / "inference" / "strata.json"
BIN_LOCAL_DOWNLOAD = REPO_ROOT / "bin" / "local-download"


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, *, status: int = 200) -> None:
        self._buf = io.BytesIO(payload)
        self.status = status
        self.headers = {"Content-Length": str(len(payload))}

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._buf.close()


def _make_range_opener(
    files_by_url: dict[str, bytes],
    *,
    support_range: bool = True,
    recorded_ranges: list[str | None] | None = None,
) -> Any:
    def _opener(req: Any, timeout: float = 60.0) -> _FakeHTTPResponse:
        del timeout
        url = req.full_url
        data = files_by_url[url]
        range_hdr = req.get_header("Range")
        if recorded_ranges is not None:
            recorded_ranges.append(range_hdr)
        if range_hdr and support_range and range_hdr.startswith("bytes="):
            start_s = range_hdr.split("=", 1)[1].split("-", 1)[0]
            start = int(start_s)
            if start >= len(data):
                raise urllib.error.HTTPError(
                    url, 416, "Range Not Satisfiable", email.message.Message(), None
                )
            return _FakeHTTPResponse(data[start:], status=206)
        return _FakeHTTPResponse(data, status=200)

    return _opener


def test_discover_active_models_from_canonical_manifest() -> None:
    artifacts = discover_active_models(
        manifest_path=CANONICAL_MANIFEST,
        router_config_path=CANONICAL_ROUTER,
        strata_config_path=CANONICAL_STRATA,
    )
    roles = {a.role for a in artifacts}
    assert roles == {"chat", "tiny", "embedding", "fim", "stt", "tts"}
    assert "rerank" not in roles
    assert "image" not in roles

    # Every active production artifact has a verified upstream URL, size, and SHA-256
    for art in artifacts:
        assert art.url is not None and art.url.startswith("https://huggingface.co/")
        assert art.expected_size is not None and art.expected_size > 0
        assert art.expected_sha256 is not None and len(art.expected_sha256) == 64

    chat_names = [a.target_path.name for a in artifacts if a.role == "chat"]
    assert "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf" in chat_names
    assert "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf" in chat_names
    assert "mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf" in chat_names

    tiny_names = [a.target_path.name for a in artifacts if a.role == "tiny"]
    assert tiny_names == ["Nanbeige4.3-3B-Q4_K_M.gguf"]

    emb_names = [a.target_path.name for a in artifacts if a.role == "embedding"]
    assert emb_names == ["Qwen3-Embedding-0.6B-Q8_0.gguf"]

    tts_labels = {a.label for a in artifacts if a.role == "tts"}
    assert "kokoro-onnx/onnx/model.onnx" in tts_labels
    assert "kokoro-onnx/kokoro-martin.onnx" in tts_labels
    assert "kokoro-onnx/tokenizer.json" in tts_labels
    assert "kokoro-onnx/voices/af_heart.bin" in tts_labels
    assert "kokoro-onnx/voices/df_victoria.bin" in tts_labels


def test_only_role_filter_and_models_dir_remapping(tmp_path: Path) -> None:
    custom_dir = tmp_path / "custom-models"
    filtered = discover_active_models(
        manifest_path=CANONICAL_MANIFEST,
        router_config_path=CANONICAL_ROUTER,
        strata_config_path=CANONICAL_STRATA,
        models_dir=custom_dir,
        only_roles=["tiny,embedding"],
    )
    assert {a.role for a in filtered} == {"tiny", "embedding"}
    assert len(filtered) == 2
    for art in filtered:
        assert art.target_path.is_relative_to(custom_dir)
    assert filtered[0].target_path == custom_dir / "text" / "Nanbeige4.3-3B-Q4_K_M.gguf"
    assert filtered[1].target_path == custom_dir / "embedding" / "Qwen3-Embedding-0.6B-Q8_0.gguf"

    with pytest.raises(ValueError, match="Unknown role"):
        discover_active_models(
            manifest_path=CANONICAL_MANIFEST,
            only_roles=["bogus-role"],
        )


def test_stt_auto_resolves_both_whisper_and_sherpa_parakeet(tmp_path: Path) -> None:
    # 1. Whisper config in local-inference.yml
    whisper_manifest = tmp_path / "whisper-manifest.yml"
    whisper_manifest.write_text(
        yaml.safe_dump(
            {
                "services": {
                    "local-stt": {
                        "enabled": True,
                        "cmd": "/usr/bin/whisper-server",
                        "args": [
                            "--model",
                            "/data/public/machine-learning/models/speech-to-text/ggml-large-v3-turbo-q5_0.bin",
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    w_arts = discover_active_models(
        manifest_path=whisper_manifest,
        models_dir=tmp_path / "models",
    )
    assert len(w_arts) == 1
    assert w_arts[0].role == "stt"
    assert (
        w_arts[0].target_path
        == tmp_path / "models" / "speech-to-text" / "ggml-large-v3-turbo-q5_0.bin"
    )
    assert "ggerganov/whisper.cpp" in (w_arts[0].url or "")

    # 2. Track 5 cutover to sherpa-onnx parakeet-tdt-0.6b-v3-int8 via --model-dir
    sherpa_manifest = tmp_path / "sherpa-manifest.yml"
    sherpa_manifest.write_text(
        yaml.safe_dump(
            {
                "services": {
                    "local-stt": {
                        "enabled": True,
                        "cmd": "$HOME/.local/bin/sherpa-stt-ctl",
                        "args": [
                            "--model-dir",
                            "/data/public/machine-learning/models/speech-to-text/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
                            "--host",
                            "127.0.0.1",
                            "--port",
                            "20090",
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    p_arts = discover_active_models(
        manifest_path=sherpa_manifest,
        models_dir=tmp_path / "models",
    )
    assert len(p_arts) == 4
    assert {a.target_path.name for a in p_arts} == {
        "encoder.int8.onnx",
        "decoder.int8.onnx",
        "joiner.int8.onnx",
        "tokens.txt",
    }
    for art in p_arts:
        assert art.role == "stt"
        assert (
            art.target_path.parent
            == tmp_path / "models" / "speech-to-text" / "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
        )
        assert "csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8" in (art.url or "")
        assert art.expected_sha256 is not None and len(art.expected_sha256) == 64


def test_download_artifact_fresh_resume_skip_and_integrity_checks(tmp_path: Path) -> None:
    payload = b"0123456789abcdef" * 1024  # 16 KiB
    expected_sha = hashlib.sha256(payload).hexdigest()
    url = "https://example.invalid/models/test.onnx"
    target = tmp_path / "kokoro-onnx" / "onnx" / "model.onnx"
    alias = tmp_path / "kokoro-onnx" / "model.onnx"

    art = ModelArtifact(
        role="tts",
        service="local-tts",
        label="kokoro-onnx/onnx/model.onnx",
        target_path=target,
        url=url,
        expected_size=len(payload),
        expected_sha256=expected_sha,
        symlink_alias=alias,
        symlink_target="onnx/model.onnx",
    )

    # 1. Missing initially
    st_missing = inspect_artifact_status(art)
    assert st_missing["status"] == "missing"

    # 2. Partial .part file triggers HTTP Range resume (206 Partial Content)
    part_path = target.with_name(f"{target.name}.part")
    part_path.parent.mkdir(parents=True, exist_ok=True)
    part_path.write_bytes(payload[:4096])
    assert inspect_artifact_status(art)["status"] == "partial"

    ranges: list[str | None] = []
    opener = _make_range_opener({url: payload}, support_range=True, recorded_ranges=ranges)
    res_resume = download_artifact(art, opener=opener, chunk_size=2048)
    assert res_resume["action"] == "resumed"
    assert res_resume["resumed_from"] == 4096
    assert ranges == ["bytes=4096-"]
    assert target.read_bytes() == payload
    assert not part_path.exists()
    assert alias.is_symlink() and os.readlink(alias) == "onnx/model.onnx"
    assert compute_sha256(target) == expected_sha

    # 3. Already present file is skipped without HTTP requests
    ranges_skip: list[str | None] = []
    opener_skip = _make_range_opener({url: payload}, recorded_ranges=ranges_skip)
    res_skip = download_artifact(art, verify_sha256=True, opener=opener_skip)
    assert res_skip["action"] == "skipped"
    assert res_skip["status"] == "present"
    assert ranges_skip == []

    # 4. SHA-256 mismatch rejects corrupt payload and cleans .part
    bad_target = tmp_path / "bad-sha.bin"
    bad_art = ModelArtifact(
        role="stt",
        service="local-stt",
        label="bad-sha.bin",
        target_path=bad_target,
        url=url,
        expected_size=len(payload),
        expected_sha256="0" * 64,
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        download_artifact(bad_art, opener=_make_range_opener({url: payload}))
    assert not bad_target.exists()
    assert not bad_target.with_name("bad-sha.bin.part").exists()

    # 5. Size mismatch rejects truncated payload and cleans .part
    trunc_target = tmp_path / "trunc.bin"
    trunc_art = ModelArtifact(
        role="stt",
        service="local-stt",
        label="trunc.bin",
        target_path=trunc_target,
        url=url,
        expected_size=len(payload) + 100,
        expected_sha256=expected_sha,
    )
    with pytest.raises(ValueError, match="Size mismatch"):
        download_artifact(trunc_art, opener=_make_range_opener({url: payload}))
    assert not trunc_target.exists()
    assert not trunc_target.with_name("trunc.bin.part").exists()

    # 6. Existing file with wrong size or wrong sha256 detected by inspect_artifact_status
    target.write_bytes(b"short")
    assert inspect_artifact_status(art)["status"] == "size_mismatch"
    target.write_bytes(b"X" * len(payload))
    assert inspect_artifact_status(art, verify_sha256=True)["status"] == "sha256_mismatch"


def test_cli_active_models_dry_run_json_and_only(tmp_path: Path) -> None:
    empty_models = tmp_path / "empty-models"
    proc = subprocess.run(
        [
            str(BIN_LOCAL_DOWNLOAD),
            "active-models",
            "--dry-run",
            "--json",
            "--models-dir",
            str(empty_models),
            "--only",
            "tiny",
            "--only",
            "embedding",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["dry_run"] is True
    assert data["count"] == 2
    assert {item["role"] for item in data["artifacts"]} == {"tiny", "embedding"}
    assert all(item["status"] == "missing" for item in data["artifacts"])
    assert all(item["target_path"].startswith(str(empty_models)) for item in data["artifacts"])
    # Dry-run must never mutate the filesystem
    assert not empty_models.exists()
