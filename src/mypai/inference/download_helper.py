#!/usr/bin/env python3
"""
download_helper.py - Helper utility for local model downloads and processing.

Provides subcommands used during model acquisition:
  1. active-models: Derive and download active production models from local-inference.yml.
  2. merge-mtp: Combine MTP auxiliary head tensors (block 40) into base GGUF models.
  3. benchmark-context: Download agent skills and build benchmark-context.md context file.
  4. hindsight-context: Download and compile multilingual hindsight benchmark context.

Usage:
  local-download active-models [--dry-run] [--models-dir <dir>] [--only <role>]
  local-download merge-mtp <base_model.gguf> <mtp_tensors.gguf> <output_model_mtp.gguf>
  local-download benchmark-context --output <output_file.md> [options]
  local-download hindsight-context --output <output_file.txt>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Tuple

import yaml

try:
    import tiktoken
except ImportError:
    tiktoken = None

try:
    import gguf  # ty: ignore[import-not-found]
    import numpy as np
except ImportError:
    np = None
    gguf = None


# Default configuration for benchmark context
DEFAULT_REPO = "https://github.com/NousResearch/hermes-agent.git"
DEFAULT_COMMIT = "a91b1c8b318ed56cda41d9043b237144facc0e96"
DEFAULT_TARGET_TOKENS = 44500
DEFAULT_TOLERANCE = 500
DEFAULT_ENCODING = "cl100k_base"

DEFAULT_HF_ENDPOINT = "https://huggingface.co"
DEFAULT_MODELS_DIR = Path("/data/public/machine-learning/models")

SERVICE_TO_ROLE: dict[str, str] = {
    "local-chat-strata": "chat",
    "local-chat": "chat",
    "local-tiny": "tiny",
    "local-embedding": "embedding",
    "local-fim": "fim",
    "local-stt": "stt",
    "local-tts": "tts",
    "local-rerank": "rerank",
    "local-image": "image",
}

VALID_MODEL_ROLES: tuple[str, ...] = (
    "chat",
    "tiny",
    "embedding",
    "fim",
    "stt",
    "tts",
    "rerank",
    "image",
)


@dataclass(frozen=True)
class ProvenanceSpec:
    """Upstream HuggingFace provenance + integrity metadata for a single model file."""

    repo: str
    revision: str
    remote_path: str
    size_bytes: int | None = None
    sha256: str | None = None

    def url(self, hf_endpoint: str | None = None) -> str:
        base = (
            hf_endpoint
            if hf_endpoint is not None
            else (os.environ.get("HF_ENDPOINT") or "").strip() or DEFAULT_HF_ENDPOINT
        ).rstrip("/")
        return f"{base}/{self.repo}/resolve/{self.revision}/{self.remote_path}"


@dataclass(frozen=True)
class BundleFileSpec:
    """One file belonging to a multi-file model directory bundle."""

    rel_path: str
    provenance: ProvenanceSpec
    symlink_alias: str | None = None
    symlink_target: str | None = None


@dataclass(frozen=True)
class ModelArtifact:
    """Concrete active-model file derived from canonical manifest + config."""

    role: str
    service: str
    label: str
    target_path: Path
    url: str | None
    expected_size: int | None = None
    expected_sha256: str | None = None
    symlink_alias: Path | None = None
    symlink_target: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "service": self.service,
            "label": self.label,
            "target_path": str(self.target_path),
            "url": self.url,
            "expected_size": self.expected_size,
            "expected_sha256": self.expected_sha256,
            "symlink_alias": str(self.symlink_alias) if self.symlink_alias else None,
            "symlink_target": self.symlink_target,
        }


# Upstream provenance keyed by artifact filename (active models themselves are
# always derived dynamically from local-inference.yml + config/inference/*).
FILE_PROVENANCE_CATALOG: dict[str, ProvenanceSpec] = {
    # Chat (Strata Qwen3.8-Flash-Next Swift 1.5 IQ3_S + Vision projector)
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf": ProvenanceSpec(
        repo="ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF",
        revision="99bb8f7f95c7aa7b24a36a7786a4f657b30f5d3d",
        remote_path="Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf",
        size_bytes=44900816736,
        sha256="46cb3996cd1a17fe8bc5ae1f9bb16869480de5a03f17f868d6047a20a46edd3b",
    ),
    "Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf": ProvenanceSpec(
        repo="ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF",
        revision="99bb8f7f95c7aa7b24a36a7786a4f657b30f5d3d",
        remote_path="Swift-Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf",
        size_bytes=38842920384,
        sha256="70ce6fb48a94fe34bd7e9a53a526be68066c64b5a5077cdc82fb31350b66b608",
    ),
    "mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf": ProvenanceSpec(
        repo="ukisai/Swift-1.5-Qwen3.8-Flash-Next-GSQ-RCO-GGUF",
        revision="99bb8f7f95c7aa7b24a36a7786a4f657b30f5d3d",
        remote_path="mmproj-Swift-Qwen3.8-Flash-Next-BF16.gguf",
        size_bytes=907543520,
        sha256="cd1140f4abba943ce8d9fa92fed8407e389954d26907efde7b72153c75bd8a60",
    ),
    # Tiny / Utility Judge (Nanbeige4.3-3B Q4_K_M)
    "Nanbeige4.3-3B-Q4_K_M.gguf": ProvenanceSpec(
        repo="mradermacher/Nanbeige4.3-3B-GGUF",
        revision="ec4196805fb2768eb6169dbbf442b22079212633",
        remote_path="Nanbeige4.3-3B.Q4_K_M.gguf",
        size_bytes=2574808512,
        sha256="5215f82b11ad20d6ce509f633253e0edab15d8049e67289258dfee484554d9eb",
    ),
    # Embedding (Qwen3-Embedding-0.6B Q8_0 with fixed EOS metadata)
    "Qwen3-Embedding-0.6B-Q8_0.gguf": ProvenanceSpec(
        repo="iyanello/Qwen3-Embedding-0.6B-GGUF",
        revision="main",
        remote_path="Qwen3-Embedding-0.6B-Q8_0.gguf",
        size_bytes=639150592,
        sha256="ee029816fb9615e361d9e444abc0059827322e665c3ed9e6bc0531efe20cddda",
    ),
    # Fast iGPU Code FIM (Qwen2.5-Coder-1.5B-Instruct Q4_K_M)
    "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf": ProvenanceSpec(
        repo="Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF",
        revision="main",
        remote_path="qwen2.5-coder-1.5b-instruct-q4_k_m.gguf",
        size_bytes=1117320768,
        sha256="cc324af070c2ecbfd324a30884d2f951a7ff756aba85cb811a6ec436933bb046",
    ),
    # Voice Activity Detection (Silero VAD ONNX for Realtime Voice WS)
    "silero_vad.onnx": ProvenanceSpec(
        repo="onnx-community/silero-vad",
        revision="e71cae966052b992a7eca6b17738916ce0eca4ec",
        remote_path="onnx/model.onnx",
        size_bytes=2243022,
        sha256="a4a068cd6cf1ea8355b84327595838ca748ec29a25bc91fc82e6c299ccdc5808",
    ),
    # STT — Whisper large-v3-turbo Q5_0
    "ggml-large-v3-turbo-q5_0.bin": ProvenanceSpec(
        repo="ggerganov/whisper.cpp",
        revision="main",
        remote_path="ggml-large-v3-turbo-q5_0.bin",
        size_bytes=574041195,
        sha256="394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2",
    ),
    # STT — sherpa-onnx Parakeet TDT 0.6B v3 INT8 individual files
    "encoder.int8.onnx": ProvenanceSpec(
        repo="csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
        revision="2bda32ec70b097a55adaa07d9a7173915b43cc78",
        remote_path="encoder.int8.onnx",
        size_bytes=652184281,
        sha256="acfc2b4456377e15d04f0243af540b7fe7c992f8d898d751cf134c3a55fd2247",
    ),
    "decoder.int8.onnx": ProvenanceSpec(
        repo="csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
        revision="2bda32ec70b097a55adaa07d9a7173915b43cc78",
        remote_path="decoder.int8.onnx",
        size_bytes=11845275,
        sha256="179e50c43d1a9de79c8a24149a2f9bac6eb5981823f2a2ed88d655b24248db4e",
    ),
    "joiner.int8.onnx": ProvenanceSpec(
        repo="csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
        revision="2bda32ec70b097a55adaa07d9a7173915b43cc78",
        remote_path="joiner.int8.onnx",
        size_bytes=6355277,
        sha256="3164c13fc2821009440d20fcb5fdc78bff28b4db2f8d0f0b329101719c0948b3",
    ),
    "tokens.txt": ProvenanceSpec(
        repo="csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
        revision="2bda32ec70b097a55adaa07d9a7173915b43cc78",
        remote_path="tokens.txt",
        size_bytes=93939,
        sha256="d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d",
    ),
    # Optional services (if enabled in local-inference.yml)
    "Qwen3-Reranker-0.6B.Q4_K_M.gguf": ProvenanceSpec(
        repo="prithivMLmods/Qwen3-Reranker-0.6B-seq-cls-GGUF",
        revision="main",
        remote_path="Qwen3-Reranker-0.6B.Q4_K_M.gguf",
    ),
    "z_image_turbo-Q8_0.gguf": ProvenanceSpec(
        repo="jayn7/Z-Image-Turbo-GGUF",
        revision="main",
        remote_path="z_image_turbo-Q8_0.gguf",
    ),
    "ae.safetensors": ProvenanceSpec(
        repo="black-forest-labs/FLUX.1-schnell",
        revision="main",
        remote_path="ae.safetensors",
    ),
    "Qwen3-4B-Q4_K_M.gguf": ProvenanceSpec(
        repo="unsloth/Qwen3-4B-GGUF",
        revision="main",
        remote_path="Qwen3-4B-Q4_K_M.gguf",
    ),
}

PARAKEET_INT8_BUNDLE_FILES: tuple[BundleFileSpec, ...] = (
    BundleFileSpec("encoder.int8.onnx", FILE_PROVENANCE_CATALOG["encoder.int8.onnx"]),
    BundleFileSpec("decoder.int8.onnx", FILE_PROVENANCE_CATALOG["decoder.int8.onnx"]),
    BundleFileSpec("joiner.int8.onnx", FILE_PROVENANCE_CATALOG["joiner.int8.onnx"]),
    BundleFileSpec("tokens.txt", FILE_PROVENANCE_CATALOG["tokens.txt"]),
)

KOKORO_BASE_FILES: tuple[BundleFileSpec, ...] = (
    BundleFileSpec(
        rel_path="onnx/model.onnx",
        provenance=ProvenanceSpec(
            repo="onnx-community/Kokoro-82M-v1.0-ONNX",
            revision="1939ad2a8e416c0acfeecc08a694d14ef25f2231",
            remote_path="onnx/model.onnx",
            size_bytes=325532232,
            sha256="8fbea51ea711f2af382e88c833d9e288c6dc82ce5e98421ea61c058ce21a34cb",
        ),
        symlink_alias="model.onnx",
        symlink_target="onnx/model.onnx",
    ),
    BundleFileSpec(
        rel_path="kokoro-martin.onnx",
        provenance=ProvenanceSpec(
            repo="Godelaune/Kokoro-82M-ONNX-German-Martin",
            revision="a1cba7fbf0e72fbae38f0a3a48ce0dc8e6077804",
            remote_path="kokoro-martin.onnx",
            size_bytes=325512630,
            sha256="c302f1d8bc7adf40a842cb550e18c39a5026bdb1afdd29dbb700b501cb49276b",
        ),
        symlink_alias="model-de.onnx",
        symlink_target="kokoro-martin.onnx",
    ),
    BundleFileSpec(
        rel_path="tokenizer.json",
        provenance=ProvenanceSpec(
            repo="onnx-community/Kokoro-82M-v1.0-ONNX",
            revision="1939ad2a8e416c0acfeecc08a694d14ef25f2231",
            remote_path="tokenizer.json",
            size_bytes=3497,
            sha256="77a02c8e164413299b4b4c403b14f8e0e1c1b727db4d46a09d6327b861060a34",
        ),
    ),
)

KOKORO_VOICE_PROVENANCE: dict[str, ProvenanceSpec] = {
    "af_heart": ProvenanceSpec(
        repo="onnx-community/Kokoro-82M-v1.0-ONNX",
        revision="1939ad2a8e416c0acfeecc08a694d14ef25f2231",
        remote_path="voices/af_heart.bin",
        size_bytes=522240,
        sha256="d583ccff3cdca2f7fae535cb998ac07e9fcb90f09737b9a41fa2734ec44a8f0b",
    ),
    "df_victoria": ProvenanceSpec(
        repo="soniqo/Kokoro-82M-German-Victoria-ONNX",
        revision="6f9913452e55d35e0db313808d679dd344329d8e",
        remote_path="voices/df_victoria.bin",
        size_bytes=522240,
        sha256="8f85dcce3fd854bd341f7c1ed4fab86a59e310dfb9d7da6a11239f087255b07f",
    ),
}


def print_usage(exit_code: int = 1) -> None:
    usage_text = """local-download - Unified helper utility for local model downloads

Usage:
  local-download <subcommand> [options]

Subcommands:
  active-models [--dry-run] [--models-dir <dir>] [--only <role>]
    Derives active production models from canonical local-inference.yml
    (+ config/inference/router.yml & config/inference/strata.json) and performs
    resumable downloads with size and SHA-256 verification.

    Options:
      --dry-run               Print active model plan and local presence status only
      --models-dir <dir>      Override base models directory (remaps canonical paths)
      --only <role>           Filter to specific role(s) (repeatable or comma-separated:
                              chat, tiny, embedding, stt, tts, rerank, image)
      --manifest <path>       Explicit path to local-inference.yml
      --router-config <path>  Explicit path to config/inference/router.yml
      --strata-config <path>  Explicit path to config/inference/strata.json
      --verify-sha256         Verify SHA-256 even for already-present local files
      --skip-sha256           Skip SHA-256 verification (size check still runs)
      --json                  Emit machine-readable JSON output

  merge-mtp <base_model.gguf> <mtp_tensors.gguf> <output_model_mtp.gguf>
    Merges MTP (Multi-Token Prediction) block 40 tensors and metadata into
    a base Qwen3.5/3.6 MoE GGUF model file.

    Positional syntax:
      local-download merge-mtp <base.gguf> <mtp.gguf> <out_mtp.gguf>

    Flag syntax:
      local-download merge-mtp --base <base.gguf> --mtp <mtp.gguf> --output <out_mtp.gguf>

  benchmark-context --output <output_file.md> [options]
    Downloads skill files from an agent repository and concatenates them
    into a benchmark context markdown file (~44.5k tokens).

    Options:
      --output <file>         Path to output benchmark context markdown file (required)
      --repo <url>            Git repository URL (default: https://github.com/NousResearch/hermes-agent.git)
      --commit <hash>         Pinned commit hash (default: a91b1c8b318ed56cda41d9043b237144facc0e96)
      --target-tokens <N>     Target token count (default: 44500)
      --tolerance <N>         Tolerance window around target token count (default: 500)
      --encoding <name>       Tiktoken encoding (default: cl100k_base)

  hindsight-context --output <output_file.txt>
    Downloads stable German, English, and Code files and compiles them
    into a single hindsight context file of exactly 131,072 characters
    (50% German, 30% English, 20% Code).

Examples:
  local-download active-models --dry-run
  local-download active-models --only stt --models-dir /tmp/models
  local-download merge-mtp base.gguf mtp.gguf merged-mtp.gguf
  local-download benchmark-context --output /path/to/benchmark-context.md
  local-download hindsight-context --output /path/to/hindsight-context.txt
"""
    print(usage_text, file=sys.stderr if exit_code != 0 else sys.stdout)
    sys.exit(exit_code)


def _format_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown"
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"


def _expand_manifest_path(raw: str) -> Path:
    expanded = os.path.expandvars(raw.replace("$HOME", str(Path.home())))
    return Path(expanded).expanduser()


def _extract_flag_values(args: list[str], flags: tuple[str, ...]) -> list[str]:
    """Extract values for ``--flag VALUE`` and ``--flag=VALUE`` occurrences in order."""
    values: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        tok = str(args[i])
        matched_eq = False
        for flag in flags:
            if tok.startswith(f"{flag}="):
                val = tok.split("=", 1)[1].strip()
                if val:
                    values.append(val)
                matched_eq = True
                break
        if matched_eq:
            i += 1
            continue
        if tok in flags and i + 1 < n:
            val = str(args[i + 1]).strip()
            if val:
                values.append(val)
            i += 2
            continue
        i += 1
    return values


def resolve_manifest_path(explicit: Path | str | None = None) -> Path:
    """Locate canonical ``local-inference.yml`` without silent duplication."""
    if explicit is not None:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Manifest not found: {p}")
        return p

    env_manifest = (os.environ.get("MYPAI_LOCAL_INFERENCE_MANIFEST") or "").strip()
    candidates: list[Path] = []
    if env_manifest:
        candidates.append(Path(env_manifest).expanduser())

    module_path = Path(__file__).resolve()
    if len(module_path.parents) >= 4:
        candidates.append(module_path.parents[3] / "local-inference.yml")
    candidates.append(Path.cwd() / "local-inference.yml")

    env_repo = (os.environ.get("MYPAI_REPO_ROOT") or "").strip()
    if env_repo:
        candidates.append(Path(env_repo).expanduser() / "local-inference.yml")

    xdg_data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    candidates.append(xdg_data / "mypai" / "local-inference.yml")
    candidates.append(xdg_config / "mypai" / "local-inference.yml")

    for cand in candidates:
        if cand.is_file():
            return cand

    searched = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"Could not locate local-inference.yml (searched: {searched}). Pass --manifest <path>."
    )


def resolve_router_config_path(
    manifest_path: Path,
    explicit: Path | str | None = None,
) -> Path | None:
    """Locate canonical ``config/inference/router.yml`` relative to manifest or XDG config."""
    if explicit is not None:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Router config not found: {p}")
        return p
    sibling = manifest_path.parent / "config" / "inference" / "router.yml"
    if sibling.is_file():
        return sibling
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    installed = xdg_config / "mypai" / "inference" / "router.yml"
    return installed if installed.is_file() else None


def resolve_strata_config_path(
    manifest_path: Path,
    raw_ref: str | None,
    explicit: Path | str | None = None,
) -> Path:
    """Locate canonical ``strata.json`` referenced by ``local-chat-strata``."""
    if explicit is not None:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Strata config not found: {p}")
        return p

    ref_name = Path(raw_ref).name if raw_ref else "strata.json"
    sibling = manifest_path.parent / "config" / "inference" / ref_name
    if sibling.is_file():
        return sibling

    if raw_ref:
        expanded = _expand_manifest_path(raw_ref)
        if expanded.is_file():
            return expanded

    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    installed = xdg_config / "mypai" / "inference" / ref_name
    if installed.is_file():
        return installed

    raise FileNotFoundError(
        f"Could not locate Strata config '{raw_ref or ref_name}' (checked {sibling}). "
        "Pass --strata-config <path>."
    )


def _detect_canonical_models_dir(manifest_data: dict[str, Any]) -> Path:
    """Infer canonical models root from ``local-inference.yml`` mounts or default."""
    services = manifest_data.get("services")
    if isinstance(services, dict):
        for svc in services.values():
            if not isinstance(svc, dict):
                continue
            mounts = svc.get("mounts")
            extra = mounts.get("extra") if isinstance(mounts, dict) else None
            if isinstance(extra, list):
                for item in extra:
                    if not isinstance(item, dict):
                        continue
                    src = str(item.get("src") or "").rstrip("/")
                    if src.endswith("/machine-learning"):
                        return Path(src) / "models"
                    if src.endswith("/models"):
                        return Path(src)
    return DEFAULT_MODELS_DIR


def _remap_models_path(
    raw_path: Path,
    *,
    canonical_models_dir: Path,
    override_models_dir: Path | None,
) -> Path:
    """Remap a canonical model path under ``override_models_dir`` when ``--models-dir`` is set."""
    if override_models_dir is None:
        return raw_path
    try:
        rel = raw_path.relative_to(canonical_models_dir)
        return override_models_dir / rel
    except ValueError:
        pass
    parts = raw_path.parts
    if "models" in parts:
        idx = parts.index("models")
        if idx + 1 < len(parts):
            return override_models_dir.joinpath(*parts[idx + 1 :])
    return override_models_dir / raw_path.name


def _parse_only_roles(raw_only: list[str] | None) -> set[str] | None:
    if not raw_only:
        return None
    roles: set[str] = set()
    for item in raw_only:
        for tok in item.split(","):
            role = tok.strip().lower()
            if role:
                roles.add(role)
    unknown = sorted(r for r in roles if r not in VALID_MODEL_ROLES)
    if unknown:
        valid_str = ", ".join(VALID_MODEL_ROLES)
        raise ValueError(f"Unknown role(s): {', '.join(unknown)}. Valid roles: {valid_str}.")
    return roles or None


def _kokoro_voice_provenance(voice: str) -> ProvenanceSpec:
    known = KOKORO_VOICE_PROVENANCE.get(voice)
    if known is not None:
        return known
    return ProvenanceSpec(
        repo="onnx-community/Kokoro-82M-v1.0-ONNX",
        revision="1939ad2a8e416c0acfeecc08a694d14ef25f2231",
        remote_path=f"voices/{voice}.bin",
        size_bytes=522240,
    )


def _artifact_from_file(
    *,
    role: str,
    service: str,
    raw_path: str,
    canonical_models_dir: Path,
    override_models_dir: Path | None,
    hf_endpoint: str | None,
) -> ModelArtifact:
    path = _remap_models_path(
        _expand_manifest_path(raw_path),
        canonical_models_dir=canonical_models_dir,
        override_models_dir=override_models_dir,
    )
    prov = FILE_PROVENANCE_CATALOG.get(path.name)
    return ModelArtifact(
        role=role,
        service=service,
        label=path.name,
        target_path=path,
        url=prov.url(hf_endpoint) if prov is not None else None,
        expected_size=prov.size_bytes if prov is not None else None,
        expected_sha256=prov.sha256 if prov is not None else None,
    )


def _is_parakeet_bundle_ref(path_str: str, cmd: str) -> bool:
    low_p = path_str.lower()
    low_c = cmd.lower()
    if "parakeet" in low_p and "int8" in low_p:
        return True
    if "sherpa" in low_p or "sherpa" in low_c:
        return not low_p.endswith((".bin", ".gguf", ".onnx", ".txt"))
    return False


def discover_active_models(
    *,
    manifest_path: Path | str | None = None,
    router_config_path: Path | str | None = None,
    strata_config_path: Path | str | None = None,
    models_dir: Path | str | None = None,
    only_roles: list[str] | None = None,
    hf_endpoint: str | None = None,
) -> list[ModelArtifact]:
    """Derive active production model artifacts from canonical ``local-inference.yml``.

    Reads ``local-inference.yml`` (plus ``config/inference/router.yml`` and
    ``config/inference/strata.json``) so enabled services, model paths, STT engine
    choice (``whisper-server`` vs. ``sherpa-onnx`` Parakeet INT8), and TTS voices
    have a single source of truth.
    """
    resolved_manifest = resolve_manifest_path(manifest_path)
    manifest_data = yaml.safe_load(resolved_manifest.read_text(encoding="utf-8"))
    if not isinstance(manifest_data, dict):
        raise ValueError(f"Invalid YAML manifest: {resolved_manifest}")

    services = manifest_data.get("services")
    if not isinstance(services, dict):
        raise ValueError(f"Manifest {resolved_manifest} has no 'services' mapping")

    resolved_router = resolve_router_config_path(resolved_manifest, router_config_path)
    router_data: dict[str, Any] = {}
    if resolved_router is not None:
        loaded_router = yaml.safe_load(resolved_router.read_text(encoding="utf-8"))
        if isinstance(loaded_router, dict):
            router_data = loaded_router

    role_filter = _parse_only_roles(only_roles)
    canonical_models_dir = _detect_canonical_models_dir(manifest_data)
    override_models_dir: Path | None = None
    if models_dir is not None:
        override_models_dir = Path(models_dir).expanduser()
    else:
        env_models_dir = (os.environ.get("LOCAL_MODELS_DIR") or "").strip()
        if env_models_dir:
            env_path = Path(env_models_dir).expanduser()
            if env_path != canonical_models_dir:
                override_models_dir = env_path

    artifacts: list[ModelArtifact] = []
    seen_targets: set[Path] = set()

    def _add(art: ModelArtifact) -> None:
        if art.target_path not in seen_targets:
            seen_targets.add(art.target_path)
            artifacts.append(art)

    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            continue
        if not svc_cfg.get("enabled", True):
            continue
        role = SERVICE_TO_ROLE.get(str(svc_name))
        if role is None:
            continue
        if role_filter is not None and role not in role_filter:
            continue

        cmd = str(svc_cfg.get("cmd") or "")
        raw_args = svc_cfg.get("args")
        args_list = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
        env_map = svc_cfg.get("env") if isinstance(svc_cfg.get("env"), dict) else {}

        if role == "chat":
            cfg_refs = _extract_flag_values(args_list, ("--config", "-c"))
            raw_strata_ref = cfg_refs[0] if cfg_refs else str(env_map.get("STRATA_CONFIG") or "")
            if raw_strata_ref or "strata" in svc_name or "strata" in cmd:
                resolved_strata = resolve_strata_config_path(
                    resolved_manifest,
                    raw_strata_ref or None,
                    strata_config_path,
                )
                strata_cfg = json.loads(resolved_strata.read_text(encoding="utf-8"))
                strata_args = (
                    [str(a) for a in strata_cfg.get("args", [])]
                    if isinstance(strata_cfg.get("args"), list)
                    else []
                )
                model_paths: list[str] = []
                model_paths.extend(
                    _extract_flag_values(
                        strata_args,
                        ("--native", "--native-dense-gguf", "--ple-gguf"),
                    )
                )
                vision_cfg = strata_cfg.get("vision")
                if isinstance(vision_cfg, dict):
                    for key in ("mmproj", "model"):
                        val = str(vision_cfg.get(key) or "").strip()
                        if val:
                            model_paths.append(val)
                for mpath in model_paths:
                    _add(
                        _artifact_from_file(
                            role=role,
                            service=str(svc_name),
                            raw_path=mpath,
                            canonical_models_dir=canonical_models_dir,
                            override_models_dir=override_models_dir,
                            hf_endpoint=hf_endpoint,
                        )
                    )
            else:
                for mpath in _extract_flag_values(args_list, ("--model", "-m")):
                    _add(
                        _artifact_from_file(
                            role=role,
                            service=str(svc_name),
                            raw_path=mpath,
                            canonical_models_dir=canonical_models_dir,
                            override_models_dir=override_models_dir,
                            hf_endpoint=hf_endpoint,
                        )
                    )

        elif role in ("tiny", "fim", "embedding", "rerank"):
            for mpath in _extract_flag_values(args_list, ("--model", "-m")):
                _add(
                    _artifact_from_file(
                        role=role,
                        service=str(svc_name),
                        raw_path=mpath,
                        canonical_models_dir=canonical_models_dir,
                        override_models_dir=override_models_dir,
                        hf_endpoint=hf_endpoint,
                    )
                )

        elif role == "stt":
            explicit_parts = _extract_flag_values(
                args_list, ("--encoder", "--decoder", "--joiner", "--tokens")
            )
            if explicit_parts:
                for mpath in explicit_parts:
                    _add(
                        _artifact_from_file(
                            role=role,
                            service=str(svc_name),
                            raw_path=mpath,
                            canonical_models_dir=canonical_models_dir,
                            override_models_dir=override_models_dir,
                            hf_endpoint=hf_endpoint,
                        )
                    )
                continue

            model_dirs = _extract_flag_values(args_list, ("--model-dir",))
            model_files = _extract_flag_values(args_list, ("--model", "-m"))
            env_dir = str(
                env_map.get("SHERPA_STT_MODEL_DIR") or env_map.get("STT_MODEL_DIR") or ""
            ).strip()

            bundle_dir_raw: str | None = None
            if model_dirs:
                bundle_dir_raw = model_dirs[0]
            elif model_files and _is_parakeet_bundle_ref(model_files[0], cmd):
                bundle_dir_raw = model_files[0]
            elif env_dir and _is_parakeet_bundle_ref(env_dir, cmd):
                bundle_dir_raw = env_dir

            if bundle_dir_raw is not None:
                base_dir = _remap_models_path(
                    _expand_manifest_path(bundle_dir_raw),
                    canonical_models_dir=canonical_models_dir,
                    override_models_dir=override_models_dir,
                )
                for spec in PARAKEET_INT8_BUNDLE_FILES:
                    _add(
                        ModelArtifact(
                            role=role,
                            service=str(svc_name),
                            label=f"{base_dir.name}/{spec.rel_path}",
                            target_path=base_dir / spec.rel_path,
                            url=spec.provenance.url(hf_endpoint),
                            expected_size=spec.provenance.size_bytes,
                            expected_sha256=spec.provenance.sha256,
                        )
                    )
            else:
                for mpath in model_files:
                    _add(
                        _artifact_from_file(
                            role=role,
                            service=str(svc_name),
                            raw_path=mpath,
                            canonical_models_dir=canonical_models_dir,
                            override_models_dir=override_models_dir,
                            hf_endpoint=hf_endpoint,
                        )
                    )

            voice_cfg = router_data.get("voice") if isinstance(router_data, dict) else None
            realtime_cfg = voice_cfg.get("realtime") if isinstance(voice_cfg, dict) else None
            vad_raw = (
                str(realtime_cfg.get("vad_model_path") or "").strip()
                if isinstance(realtime_cfg, dict)
                else ""
            )
            if vad_raw:
                _add(
                    _artifact_from_file(
                        role="stt",
                        service="local-router",
                        raw_path=vad_raw,
                        canonical_models_dir=canonical_models_dir,
                        override_models_dir=override_models_dir,
                        hf_endpoint=hf_endpoint,
                    )
                )

        elif role == "tts":
            tts_dirs = _extract_flag_values(args_list, ("--model-dir",))
            raw_tts_dir = (
                tts_dirs[0]
                if tts_dirs
                else str(canonical_models_dir / "text-to-speech" / "kokoro-onnx")
            )
            base_dir = _remap_models_path(
                _expand_manifest_path(raw_tts_dir),
                canonical_models_dir=canonical_models_dir,
                override_models_dir=override_models_dir,
            )
            for spec in KOKORO_BASE_FILES:
                alias_path = base_dir / spec.symlink_alias if spec.symlink_alias else None
                _add(
                    ModelArtifact(
                        role=role,
                        service=str(svc_name),
                        label=f"kokoro-onnx/{spec.rel_path}",
                        target_path=base_dir / spec.rel_path,
                        url=spec.provenance.url(hf_endpoint),
                        expected_size=spec.provenance.size_bytes,
                        expected_sha256=spec.provenance.sha256,
                        symlink_alias=alias_path,
                        symlink_target=spec.symlink_target,
                    )
                )

            voices: list[str] = []
            for v in _extract_flag_values(
                args_list, ("--default-voice-en", "--default-voice-de", "--default-voice")
            ):
                if v not in voices:
                    voices.append(v)
            voice_cfg = router_data.get("voice")
            if isinstance(voice_cfg, dict):
                for key in ("en_voice", "de_voice"):
                    v = str(voice_cfg.get(key) or "").strip()
                    if v and v not in voices:
                        voices.append(v)
            for voice in voices:
                vprov = _kokoro_voice_provenance(voice)
                _add(
                    ModelArtifact(
                        role=role,
                        service=str(svc_name),
                        label=f"kokoro-onnx/voices/{voice}.bin",
                        target_path=base_dir / "voices" / f"{voice}.bin",
                        url=vprov.url(hf_endpoint),
                        expected_size=vprov.size_bytes,
                        expected_sha256=vprov.sha256,
                    )
                )

        elif role == "image":
            for mpath in _extract_flag_values(args_list, ("--diffusion-model", "--vae", "--llm")):
                _add(
                    _artifact_from_file(
                        role=role,
                        service=str(svc_name),
                        raw_path=mpath,
                        canonical_models_dir=canonical_models_dir,
                        override_models_dir=override_models_dir,
                        hf_endpoint=hf_endpoint,
                    )
                )

    return artifacts


def compute_sha256(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Stream-hash a file with SHA-256 without loading it into memory."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def inspect_artifact_status(
    artifact: ModelArtifact,
    *,
    verify_sha256: bool = False,
) -> dict[str, Any]:
    """Check whether an active model artifact is present, partial, or mismatched on disk."""
    target = artifact.target_path
    part_path = target.with_name(f"{target.name}.part")
    actual_size: int | None = None
    actual_sha256: str | None = None

    if target.is_file():
        actual_size = target.stat().st_size
        if artifact.expected_size is not None and actual_size != artifact.expected_size:
            status = "size_mismatch"
        elif verify_sha256 and artifact.expected_sha256:
            actual_sha256 = compute_sha256(target)
            status = (
                "present"
                if actual_sha256.lower() == artifact.expected_sha256.lower()
                else "sha256_mismatch"
            )
        else:
            status = "present"
    elif part_path.is_file():
        actual_size = part_path.stat().st_size
        status = "partial"
    else:
        status = "missing"

    return {
        **artifact.to_dict(),
        "status": status,
        "actual_size": actual_size,
        "actual_sha256": actual_sha256,
    }


def _ensure_symlink_alias(artifact: ModelArtifact) -> None:
    if artifact.symlink_alias is None or not artifact.symlink_target:
        return
    alias = artifact.symlink_alias
    if alias.is_symlink():
        try:
            if os.readlink(alias) == artifact.symlink_target:
                return
            alias.unlink()
        except OSError:
            return
    elif alias.exists():
        return
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(artifact.symlink_target)


def download_artifact(
    artifact: ModelArtifact,
    *,
    verify_sha256: bool = False,
    skip_sha256: bool = False,
    opener: Any = None,
    chunk_size: int = 1024 * 1024,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Download one model artifact with HTTP Range resume and size/SHA-256 verification."""
    info = inspect_artifact_status(artifact, verify_sha256=verify_sha256 and not skip_sha256)
    if info["status"] == "present":
        _ensure_symlink_alias(artifact)
        return {**info, "action": "skipped", "resumed_from": 0}

    if not artifact.url:
        raise RuntimeError(
            f"No upstream download URL known for {artifact.role}/{artifact.label} "
            f"({artifact.target_path})"
        )

    target = artifact.target_path
    target.parent.mkdir(parents=True, exist_ok=True)
    part_path = target.with_name(f"{target.name}.part")

    resume_offset = 0
    if part_path.is_file():
        existing_part_size = part_path.stat().st_size
        if artifact.expected_size is not None and existing_part_size > artifact.expected_size:
            part_path.unlink()
        elif existing_part_size > 0:
            resume_offset = existing_part_size

    headers: dict[str, str] = {"User-Agent": "mypai-local-download/1.0"}
    hf_token = (
        os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or ""
    ).strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"
    if resume_offset > 0:
        headers["Range"] = f"bytes={resume_offset}-"

    open_fn = opener or urllib.request.urlopen

    def _fetch_into_part(
        req_headers: dict[str, str], initial_offset: int
    ) -> tuple[int, int | None]:
        req = urllib.request.Request(artifact.url or "", headers=req_headers)
        with open_fn(req, timeout=timeout) as resp:
            status_code = getattr(resp, "status", None)
            if status_code is None and hasattr(resp, "getcode"):
                status_code = resp.getcode()
            resp_headers = getattr(resp, "headers", None)
            content_len_raw = resp_headers.get("Content-Length") if resp_headers else None
            content_len = (
                int(content_len_raw)
                if content_len_raw and str(content_len_raw).strip().isdigit()
                else None
            )

            appending = bool(initial_offset > 0 and status_code == 206)
            mode = "ab" if appending else "wb"
            effective_offset = initial_offset if appending else 0
            written = 0
            with part_path.open(mode) as out_fh:
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    out_fh.write(chunk)
                    written += len(chunk)

            expected_from_http = (
                (effective_offset + content_len) if content_len is not None else None
            )
            return effective_offset, expected_from_http

    actual_resumed_from = 0
    expected_from_http: int | None = None
    try:
        actual_resumed_from, expected_from_http = _fetch_into_part(headers, resume_offset)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and resume_offset > 0:
            if artifact.expected_size is not None and resume_offset == artifact.expected_size:
                actual_resumed_from = resume_offset
            else:
                part_path.unlink(missing_ok=True)
                headers.pop("Range", None)
                actual_resumed_from, expected_from_http = _fetch_into_part(headers, 0)
        else:
            raise

    actual_size = part_path.stat().st_size
    if artifact.expected_size is not None and actual_size != artifact.expected_size:
        part_path.unlink(missing_ok=True)
        raise ValueError(
            f"Size mismatch for {artifact.label}: expected {artifact.expected_size} bytes, "
            f"got {actual_size} bytes"
        )
    if (
        artifact.expected_size is None
        and expected_from_http is not None
        and actual_size != expected_from_http
    ):
        part_path.unlink(missing_ok=True)
        raise ValueError(
            f"Incomplete download for {artifact.label}: expected {expected_from_http} bytes "
            f"from HTTP Content-Length, got {actual_size} bytes"
        )

    actual_sha256: str | None = None
    if not skip_sha256 and artifact.expected_sha256:
        actual_sha256 = compute_sha256(part_path, chunk_size=chunk_size)
        if actual_sha256.lower() != artifact.expected_sha256.lower():
            part_path.unlink(missing_ok=True)
            raise ValueError(
                f"SHA-256 mismatch for {artifact.label}: expected {artifact.expected_sha256}, "
                f"got {actual_sha256}"
            )

    os.replace(part_path, target)
    _ensure_symlink_alias(artifact)
    return {
        **artifact.to_dict(),
        "status": "present",
        "action": "resumed" if actual_resumed_from > 0 else "downloaded",
        "resumed_from": actual_resumed_from,
        "actual_size": actual_size,
        "actual_sha256": actual_sha256,
    }


def run_active_models(args: argparse.Namespace) -> int:
    """Execute ``local-download active-models`` CLI subcommand."""
    try:
        artifacts = discover_active_models(
            manifest_path=args.manifest,
            router_config_path=args.router_config,
            strata_config_path=args.strata_config,
            models_dir=args.models_dir,
            only_roles=args.only,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    results: list[dict[str, Any]] = []
    if args.dry_run:
        for art in artifacts:
            res = inspect_artifact_status(
                art,
                verify_sha256=bool(args.verify_sha256 and not args.skip_sha256),
            )
            res["action"] = "dry-run"
            results.append(res)
    else:
        for art in artifacts:
            try:
                res = download_artifact(
                    art,
                    verify_sha256=bool(args.verify_sha256),
                    skip_sha256=bool(args.skip_sha256),
                )
            except Exception as exc:
                print(
                    f"Error downloading {art.role}/{art.label}: {exc}",
                    file=sys.stderr,
                )
                return 1
            results.append(res)

    if args.json:
        print(
            json.dumps(
                {
                    "dry_run": bool(args.dry_run),
                    "count": len(results),
                    "artifacts": results,
                },
                indent=2,
            )
        )
        return 0

    mode = "DRY-RUN" if args.dry_run else "ACTIVE MODELS"
    print(f"[{mode}] {len(results)} artifact(s) derived from canonical local-inference.yml:")
    current_role: str | None = None
    for item in results:
        if item["role"] != current_role:
            current_role = str(item["role"])
            print(f"\nRole: {current_role} ({item['service']})")
        size_str = _format_bytes(item.get("expected_size") or item.get("actual_size"))
        sha_short = (
            str(item["expected_sha256"])[:12] + "..." if item.get("expected_sha256") else "none"
        )
        status_label = str(item.get("status", "unknown"))
        action_label = str(item.get("action", ""))
        print(
            f"  - [{status_label}/{action_label}] {item['label']} ({size_str}, sha256={sha_short})"
        )
        print(f"      path: {item['target_path']}")
        print(f"      url:  {item['url'] or '(unknown upstream source)'}")
    return 0


# MTP merging logic
def run_merge_mtp(base_path: str, mtp_path: str, out_path: str) -> None:
    if gguf is None or np is None:
        print(
            "Error: 'gguf' and 'numpy' Python packages are required for merge-mtp.",
            file=sys.stderr,
        )
        sys.exit(1)

    if not os.path.isfile(base_path):
        print(f"Error: Base model file not found: {base_path}", file=sys.stderr)
        sys.exit(1)
    if not os.path.isfile(mtp_path):
        print(f"Error: MTP model file not found: {mtp_path}", file=sys.stderr)
        sys.exit(1)

    print(f"Loading base model: {base_path}")
    main_reader = gguf.GGUFReader(base_path)
    print(f"Loading MTP draft tensors: {mtp_path}")
    mtp_reader = gguf.GGUFReader(mtp_path)

    arch = "qwen35moe"
    if "general.architecture" in main_reader.fields:
        arch_field = main_reader.fields["general.architecture"]
        arch = arch_field.parts[-1].tobytes().decode("utf-8", errors="ignore")

    print(f"Creating merged GGUF writer for architecture '{arch}': {out_path}")
    writer = gguf.GGUFWriter(out_path, arch)

    mtp_override_keys = {"qwen35moe.block_count", "qwen35moe.nextn_predict_layers"}

    for key, field in main_reader.fields.items():
        if key.startswith("GGUF.") or key == "general.architecture":
            continue

        if key == "qwen35moe.block_count":
            original_blocks = int(np.frombuffer(field.parts[-1], dtype=np.uint32)[0])
            new_blocks = original_blocks + 1
            print(f"Updating {key}: {original_blocks} -> {new_blocks}")
            writer.add_uint32(key, new_blocks)
            continue

        if key in mtp_override_keys:
            continue

        val_type = field.types[0]
        val = field.parts[-1]

        if val_type == gguf.GGUFValueType.UINT32:
            writer.add_uint32(key, int(np.frombuffer(val, dtype=np.uint32)[0]))
        elif val_type == gguf.GGUFValueType.UINT64:
            writer.add_uint64(key, int(np.frombuffer(val, dtype=np.uint64)[0]))
        elif val_type == gguf.GGUFValueType.INT32:
            writer.add_int32(key, int(np.frombuffer(val, dtype=np.int32)[0]))
        elif val_type == gguf.GGUFValueType.FLOAT32:
            writer.add_float32(key, float(np.frombuffer(val, dtype=np.float32)[0]))
        elif val_type == gguf.GGUFValueType.STRING:
            writer.add_string(key, val.tobytes().decode("utf-8", errors="ignore"))
        elif val_type == gguf.GGUFValueType.ARRAY:
            elem_type = field.types[1]
            count = int(np.frombuffer(field.parts[4], dtype=np.uint64)[0])
            if elem_type == gguf.GGUFValueType.INT32:
                arr_parts = field.parts[5 : 5 + count]
                arr_val = [int(np.frombuffer(p, dtype=np.int32)[0]) for p in arr_parts]
                writer.add_array(key, arr_val)
            elif elem_type == gguf.GGUFValueType.FLOAT32:
                arr_parts = field.parts[5 : 5 + count]
                arr_val = [float(np.frombuffer(p, dtype=np.float32)[0]) for p in arr_parts]
                writer.add_array(key, arr_val)
            elif elem_type == gguf.GGUFValueType.STRING:
                arr_val = [field.parts[5 + i * 2 + 1].tobytes() for i in range(count)]
                writer.add_array(key, arr_val)
            else:
                print(
                    f"Warning: Unhandled array element type {elem_type} for key {key}",
                    file=sys.stderr,
                )

    for key, field in mtp_reader.fields.items():
        if key.startswith("GGUF."):
            continue
        val = field.parts[-1]
        val_type = field.types[0]
        if val_type == gguf.GGUFValueType.UINT32:
            val_int = int(np.frombuffer(val, dtype=np.uint32)[0])
            print(f"Adding MTP metadata {key} = {val_int}")
            writer.add_uint32(key, val_int)

    print(f"Copying {len(main_reader.tensors)} base model tensors...")
    for tensor in main_reader.tensors:
        writer.add_tensor(tensor.name, tensor.data, raw_dtype=tensor.tensor_type)

    print(f"Appending {len(mtp_reader.tensors)} MTP tensors...")
    for tensor in mtp_reader.tensors:
        writer.add_tensor(tensor.name, tensor.data, raw_dtype=tensor.tensor_type)

    print("Writing GGUF header and metadata...")
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    print("Writing tensor binary data...")
    writer.write_tensors_to_file()
    writer.close()
    print(f"Successfully merged GGUF model written to: {out_path}")


# Benchmark context logic
def setup_temp_repo(repo_url: str, commit_hash: str, temp_dir: str) -> None:
    if os.path.exists(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)
    os.makedirs(temp_dir, exist_ok=True)

    try:
        subprocess.run(["git", "init"], cwd=temp_dir, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(
            ["git", "remote", "add", "origin", repo_url],
            cwd=temp_dir,
            check=True,
            stdout=subprocess.DEVNULL,
        )

        print(f"Fetching commit {commit_hash} from {repo_url}...")
        fetch_res = subprocess.run(
            ["git", "fetch", "--depth", "1", "origin", commit_hash],
            cwd=temp_dir,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )

        if fetch_res.returncode != 0:
            print(
                "Direct commit fetch failed or not supported. Falling back to fetching main branch..."
            )
            subprocess.run(
                ["git", "fetch", "--depth", "50", "origin"],
                cwd=temp_dir,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        subprocess.run(
            ["git", "checkout", commit_hash],
            cwd=temp_dir,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(f"Successfully checked out commit {commit_hash}.")

    except subprocess.CalledProcessError as e:
        print(f"Git command failed during setup: {e}", file=sys.stderr)
        cleanup_temp_repo(temp_dir)
        raise RuntimeError("Failed to clone/fetch repository.") from e


def cleanup_temp_repo(temp_dir: str) -> None:
    if os.path.exists(temp_dir):
        shutil.rmtree(temp_dir, ignore_errors=True)


def find_skill_files(repo_dir: str) -> List[str]:
    skill_files: List[str] = []
    for root, _, files in os.walk(repo_dir):
        for file in files:
            if file == "SKILL.md":
                skill_files.append(os.path.join(root, file))

    if not skill_files:
        for root, _, files in os.walk(repo_dir):
            parts = root.split(os.sep)
            if "skills" in parts or ".claude" in parts:
                for file in files:
                    if file.endswith(".md"):
                        skill_files.append(os.path.join(root, file))

    return sorted(skill_files)


def count_tokens(content: str, encoding_name: str) -> int:
    if tiktoken is not None:
        try:
            encoding = tiktoken.get_encoding(encoding_name)
            return len(encoding.encode(content, disallowed_special=()))
        except Exception as e:
            print(f"Error during token counting: {e}", file=sys.stderr)
    return len(content) // 4


def select_skills(
    skills_data: List[Tuple[str, str, int]], target: int, tolerance: int
) -> List[Tuple[str, str, int]]:
    total_available_tokens = sum(tokens for _, _, tokens in skills_data)
    if total_available_tokens < target - tolerance:
        print(
            f"Warning: Total available tokens ({total_available_tokens}) is less than "
            f"the target minimum ({target - tolerance}). Selecting all available skills.",
            file=sys.stderr,
        )
        return skills_data

    selected: List[Tuple[str, str, int]] = []
    current_tokens = 0
    for path, content, tokens in skills_data:
        if current_tokens + tokens <= target + tolerance:
            selected.append((path, content, tokens))
            current_tokens += tokens
        if target - tolerance <= current_tokens <= target + tolerance:
            return selected

    selected = []
    current_tokens = 0
    sorted_skills = sorted(skills_data, key=lambda x: x[2], reverse=True)
    for path, content, tokens in sorted_skills:
        if current_tokens + tokens <= target + tolerance:
            selected.append((path, content, tokens))
            current_tokens += tokens
        if target - tolerance <= current_tokens <= target + tolerance:
            return sorted(selected, key=lambda x: x[0])

    return selected


def run_benchmark_context(args: argparse.Namespace) -> None:
    script_dir = os.path.dirname(os.path.abspath(__file__))
    workspace_root = os.path.dirname(script_dir)
    scratch_dir = os.path.join(workspace_root, "scratch")
    temp_dir = os.path.join(scratch_dir, "tmp_skills_clone")

    try:
        setup_temp_repo(args.repo, args.commit, temp_dir)
        skill_files = find_skill_files(temp_dir)
        if not skill_files:
            print(
                "Error: No skill files discovered in the checked out repository.",
                file=sys.stderr,
            )
            sys.exit(1)

        print(f"Discovered {len(skill_files)} skill files. Counting tokens...")

        skills_data: List[Tuple[str, str, int]] = []
        for file_path in skill_files:
            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    content = f.read()
                tokens = count_tokens(content, args.encoding)
                skills_data.append((file_path, content, tokens))
            except Exception as e:
                print(f"Warning: Failed to read {file_path}: {e}", file=sys.stderr)

        selected_skills = select_skills(skills_data, args.target_tokens, args.tolerance)
        selected_token_sum = sum(tokens for _, _, tokens in selected_skills)

        print(
            f"Selected {len(selected_skills)} skills with total token count: {selected_token_sum}"
        )

        output_dir = os.path.dirname(os.path.abspath(args.output))
        os.makedirs(output_dir, exist_ok=True)

        concatenated_content = (
            "\n\n".join(content.strip() for _, content, _ in selected_skills) + "\n"
        )

        with open(args.output, "w", encoding="utf-8") as f:
            f.write(concatenated_content)

        print(f"Successfully generated skill context file at: {args.output}")

    finally:
        cleanup_temp_repo(temp_dir)


# Hindsight context logic
def download_text(url: str) -> str:
    import urllib.request

    print(f"Downloading from: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30.0) as response:
        return response.read().decode("utf-8", errors="ignore")


def run_hindsight_context(output_path: str) -> None:
    german_url = "https://raw.githubusercontent.com/git/git/master/po/de.po"
    english_url = (
        "https://raw.githubusercontent.com/python/cpython/main/Doc/tutorial/controlflow.rst"
    )
    code_url = "https://raw.githubusercontent.com/python/cpython/main/Lib/ast.py"

    print("Building Hindsight benchmark context file...")
    try:
        german_text = download_text(german_url)
        english_text = download_text(english_url)
        code_text = download_text(code_url)
    except Exception as e:
        import sys

        print(f"Error downloading component files: {e}", file=sys.stderr)
        sys.exit(1)

    target_total = 131072
    german_len = int(target_total * 0.5)  # 65536
    english_len = int(target_total * 0.3)  # 39321
    code_len = target_total - german_len - english_len  # 26215

    # Check if we have enough content
    if (
        len(german_text) < german_len
        or len(english_text) < english_len
        or len(code_text) < code_len
    ):
        import sys

        print(
            f"Error: Downloaded text lengths (German: {len(german_text)}, English: {len(english_text)}, Code: {len(code_text)}) "
            f"are shorter than required slices ({german_len}, {english_len}, {code_len}).",
            file=sys.stderr,
        )
        sys.exit(1)

    hindsight_content = german_text[:german_len] + english_text[:english_len] + code_text[:code_len]

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(hindsight_content)

    print(
        f"Successfully generated Hindsight context file at: {output_path} (length: {len(hindsight_content)} chars)"
    )


# Main entrypoint
def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        print_usage(exit_code=0 if len(sys.argv) >= 2 and sys.argv[1] in ("-h", "--help") else 1)

    subcommand = sys.argv[1]

    if subcommand == "active-models":
        parser = argparse.ArgumentParser(
            prog="local-download active-models",
            description="Derive and download active production models from local-inference.yml.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show planned active models and local status without downloading.",
        )
        parser.add_argument(
            "--models-dir",
            type=str,
            default=None,
            help="Override base models directory (remaps canonical model paths).",
        )
        parser.add_argument(
            "--only",
            action="append",
            default=None,
            help="Filter to specific role(s), repeatable or comma-separated (chat,tiny,embedding,stt,tts).",
        )
        parser.add_argument(
            "--manifest",
            type=str,
            default=None,
            help="Explicit path to local-inference.yml.",
        )
        parser.add_argument(
            "--router-config",
            type=str,
            default=None,
            help="Explicit path to config/inference/router.yml.",
        )
        parser.add_argument(
            "--strata-config",
            type=str,
            default=None,
            help="Explicit path to config/inference/strata.json.",
        )
        parser.add_argument(
            "--verify-sha256",
            action="store_true",
            help="Verify SHA-256 even for already-present files.",
        )
        parser.add_argument(
            "--skip-sha256",
            action="store_true",
            help="Skip SHA-256 verification (size check still runs).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Print JSON output.",
        )
        parsed_args = parser.parse_args(sys.argv[2:])
        rc = run_active_models(parsed_args)
        if rc != 0:
            sys.exit(rc)

    elif subcommand == "merge-mtp":
        # Check positional vs flag args
        if len(sys.argv) == 5 and not sys.argv[2].startswith("-"):
            base_path = sys.argv[2]
            mtp_path = sys.argv[3]
            out_path = sys.argv[4]
        else:
            parser = argparse.ArgumentParser(
                prog="download-helper.py merge-mtp",
                description="Merge MTP tensors into GGUF model.",
            )
            parser.add_argument("--base", required=True, help="Base GGUF model path")
            parser.add_argument("--mtp", required=True, help="MTP GGUF model path")
            parser.add_argument("--output", required=True, help="Output merged GGUF model path")
            parsed_args = parser.parse_args(sys.argv[2:])
            base_path = parsed_args.base
            mtp_path = parsed_args.mtp
            out_path = parsed_args.output

        run_merge_mtp(base_path, mtp_path, out_path)

    elif subcommand in ("benchmark-context", "build-context"):
        parser = argparse.ArgumentParser(
            prog=f"download-helper.py {subcommand}",
            description="Download skills and concatenate them to a target token limit.",
        )
        parser.add_argument(
            "--output",
            type=str,
            required=True,
            help="Path where the concatenated benchmark context file should be written",
        )
        parser.add_argument(
            "--repo",
            type=str,
            default=DEFAULT_REPO,
            help=f"Git repository URL to download skills from (default: {DEFAULT_REPO})",
        )
        parser.add_argument(
            "--commit",
            type=str,
            default=DEFAULT_COMMIT,
            help=f"Pinned commit hash to checkout (default: {DEFAULT_COMMIT})",
        )
        parser.add_argument(
            "--target-tokens",
            type=int,
            default=DEFAULT_TARGET_TOKENS,
            help=f"Target token count (default: {DEFAULT_TARGET_TOKENS})",
        )
        parser.add_argument(
            "--tolerance",
            type=int,
            default=DEFAULT_TOLERANCE,
            help=f"Tolerance window around target token count (default: {DEFAULT_TOLERANCE})",
        )
        parser.add_argument(
            "--encoding",
            type=str,
            default=DEFAULT_ENCODING,
            help=f"Tiktoken encoding name (default: {DEFAULT_ENCODING})",
        )
        parsed_args = parser.parse_args(sys.argv[2:])
        run_benchmark_context(parsed_args)

    elif subcommand == "hindsight-context":
        parser = argparse.ArgumentParser(
            prog="download-helper.py hindsight-context",
            description="Download and compile a multilingual hindsight context file.",
        )
        parser.add_argument(
            "--output",
            type=str,
            required=True,
            help="Path where the compiled hindsight context file should be written",
        )
        parsed_args = parser.parse_args(sys.argv[2:])
        run_hindsight_context(parsed_args.output)

    else:
        print(f"Error: Unknown subcommand '{subcommand}'\n", file=sys.stderr)
        print_usage(exit_code=1)


if __name__ == "__main__":
    main()
