"""Unified dictation & transcript cleanup pipeline for local-router.

Forwards uploaded audio to CPU ``sherpa-onnx`` STT, then passes the raw
transcript to iGPU ``local-tiny`` (with ``reasoning_budget=0`` /
``enable_thinking=False``) for fast filler removal, punctuation/capitalization
cleanup, and custom vocabulary normalization.

Fail-safe guarantee: if ``local-tiny`` fails, times out, is disabled, or returns
an empty response, the pipeline returns ``raw_text`` as ``text`` with
``cleanup_fallback: True`` so user speech is never lost.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from mypai.defaults import DEFAULT_STT_MODEL, DEFAULT_TINY_MODEL
from mypai.http_clients import build_router_headers, extract_openai_choice_text
from mypai.prompts import render_prompt_asset

log = logging.getLogger(__name__)

DictationLanguage = Literal["en", "de", "auto"]
DictationStyle = Literal["clean", "verbatim", "notes"]

ALLOWED_DICTATION_LANGUAGES: frozenset[str] = frozenset({"en", "de", "auto"})
ALLOWED_DICTATION_STYLES: frozenset[str] = frozenset({"clean", "verbatim", "notes"})

DICTATION_CLEANUP_PROMPT_ASSET = "dictation-cleanup.md"
DEFAULT_DICTATION_STT_MODEL = DEFAULT_STT_MODEL
DEFAULT_REPORTED_STT_MODEL = "parakeet-tdt-0.6b-v3"
DEFAULT_DICTATION_CLEANUP_MODEL = DEFAULT_TINY_MODEL
DEFAULT_DICTATION_CLEANUP_TIMEOUT = 15.0
DEFAULT_DICTATION_MAX_TOKENS_MIN = 256
DEFAULT_DICTATION_MAX_TOKENS_CAP = 4096


def compute_cleanup_max_tokens(raw_text: str) -> int:
    """Return an explicit bounded ``max_tokens`` budget for dictation cleanup."""
    return max(
        DEFAULT_DICTATION_MAX_TOKENS_MIN,
        min(DEFAULT_DICTATION_MAX_TOKENS_CAP, len(raw_text) * 2 + 128),
    )


def normalize_tiny_chat_url(tiny_url: str) -> str:
    """Resolve ``/v1/chat/completions`` cleanly without doubling ``/v1`` or hitting bare ``/v1``."""
    root = tiny_url.strip().rstrip("/")
    if root.endswith("/v1/chat/completions"):
        return root
    if root.endswith("/v1"):
        root = root[:-3]
    return f"{root}/v1/chat/completions"


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)
_DE_UMLAUT_RE = re.compile(r"[äöüÄÖÜß]")
_WORD_RE = re.compile(r"[a-zäöüß]+")
_DE_HINTS: frozenset[str] = frozenset(
    {
        "und",
        "der",
        "die",
        "das",
        "nicht",
        "ist",
        "ich",
        "mit",
        "für",
        "auf",
        "ein",
        "eine",
        "wir",
        "bitte",
        "danke",
        "hallo",
        "guten",
        "oder",
        "aber",
        "wenn",
        "weil",
        "dass",
        "können",
        "müssen",
    }
)
_EN_HINTS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "is",
        "are",
        "to",
        "of",
        "for",
        "with",
        "this",
        "that",
        "not",
        "you",
        "we",
        "please",
        "hello",
        "thanks",
        "but",
        "when",
        "would",
        "should",
    }
)


@dataclass(slots=True)
class DictationResult:
    """Structured result returned by ``POST /v1/audio/dictations``."""

    raw_text: str
    text: str
    language: str
    duration_s: float
    stt_ms: int
    cleanup_ms: int
    model_stt: str
    model_cleanup: str
    cleanup_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "raw_text": self.raw_text,
            "text": self.text,
            "language": self.language,
            "duration_s": round(self.duration_s, 3),
            "stt_ms": self.stt_ms,
            "cleanup_ms": self.cleanup_ms,
            "model_stt": self.model_stt,
            "model_cleanup": self.model_cleanup,
        }
        if self.cleanup_fallback:
            payload["cleanup_fallback"] = True
        return payload


def normalize_dictation_language(raw: str | None) -> DictationLanguage:
    """Normalize language parameter to ``en``, ``de``, or ``auto``."""
    if not raw:
        return "auto"
    low = raw.strip().lower()
    if low in ("", "auto"):
        return "auto"
    if low in ("de", "german", "deutsch") or low.startswith(("de-", "de_")):
        return "de"
    if low in ("en", "english") or low.startswith(("en-", "en_")):
        return "en"
    raise ValueError(f"Unsupported dictation language {raw!r}; allowed: en, de, auto")


def normalize_dictation_style(raw: str | None) -> DictationStyle:
    """Normalize style parameter to ``clean``, ``verbatim``, or ``notes``."""
    if not raw or not raw.strip():
        return "clean"
    low = raw.strip().lower()
    if low == "clean":
        return "clean"
    if low == "verbatim":
        return "verbatim"
    if low == "notes":
        return "notes"
    raise ValueError(f"Unsupported dictation style {raw!r}; allowed: clean, verbatim, notes")


def parse_vocabulary(raw: str | list[str] | None) -> list[str]:
    """Parse comma-separated or list vocabulary terms into clean unique tokens."""
    if raw is None:
        return []
    items = raw if isinstance(raw, list) else str(raw).split(",")
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        term = " ".join(str(item).strip().split())
        if term and term.lower() not in seen:
            seen.add(term.lower())
            out.append(term)
            if len(out) >= 128:
                break
    return out


def detect_transcript_language(text: str, *, default: str = "en") -> str:
    """Lightweight deterministic DE/EN detector for auto-language dictations."""
    if not text.strip():
        return default
    umlauts = len(_DE_UMLAUT_RE.findall(text))
    words = _WORD_RE.findall(text.lower())
    de_score = umlauts * 2 + sum(1 for w in words if w in _DE_HINTS)
    en_score = sum(1 for w in words if w in _EN_HINTS)
    if de_score > en_score:
        return "de"
    if en_score > de_score:
        return "en"
    return default


def strip_thinking_tags(text: str) -> str:
    """Defensively strip any ``<think>...</think>`` tags from LLM output."""
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _THINK_OPEN_RE.sub("", cleaned)
    return cleaned.strip()


def build_cleanup_messages(
    raw_text: str,
    *,
    language: str = "auto",
    style: DictationStyle = "clean",
    vocabulary: list[str] | None = None,
) -> list[dict[str, str]]:
    """Build tight zero-thinking system & user messages for transcript cleanup."""
    if style == "verbatim":
        style_rules = (
            "Preserve the speaker's exact wording. Only fix obvious punctuation, "
            "capitalization, spacing, and custom vocabulary spellings."
        )
    elif style == "notes":
        style_rules = (
            "Remove fillers, stutters, and false starts, then format the spoken content "
            "as concise, well-punctuated bullet-point notes."
        )
    else:
        style_rules = (
            "Remove filler words (e.g. um, uh, like, äh, ähm, halt), stutters, and false starts. "
            "Fix punctuation, capitalization, numbers, and obvious speech-recognition errors "
            "into natural, clean prose."
        )

    lang_hint = (
        "Keep the output strictly in German (de)."
        if language == "de"
        else "Keep the output strictly in English (en)."
        if language == "en"
        else "Preserve the speaker's original language (German or English); never translate."
    )

    vocabulary_section = ""
    if vocabulary:
        vocabulary_section = (
            "\nPreferred spellings for names, acronyms, and domain terms: "
            + ", ".join(vocabulary)
            + "."
        )

    system_prompt = render_prompt_asset(
        DICTATION_CLEANUP_PROMPT_ASSET,
        {
            "style_rules": style_rules,
            "language_hint": lang_hint,
            "vocabulary_section": vocabulary_section,
        },
    )

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": raw_text},
    ]


async def cleanup_transcript(
    http_client: httpx.AsyncClient,
    *,
    tiny_url: str,
    raw_text: str,
    language: str = "auto",
    style: DictationStyle = "clean",
    vocabulary: list[str] | None = None,
    model: str = DEFAULT_DICTATION_CLEANUP_MODEL,
    timeout_seconds: float = DEFAULT_DICTATION_CLEANUP_TIMEOUT,
    agent: str = "dictation",
    enabled: bool = True,
) -> tuple[str, int, bool]:
    """Clean *raw_text* via the configured ``local-tiny`` backend.

    Returns ``(cleaned_text, cleanup_ms, used_fallback)``.
    Never raises on LLM/network failures — falls back to ``raw_text`` safely.
    """
    stripped = raw_text.strip()
    if not stripped:
        return "", 0, False
    if not enabled:
        return stripped, 0, True

    target = normalize_tiny_chat_url(tiny_url)
    max_tokens = compute_cleanup_max_tokens(stripped)
    payload: dict[str, Any] = {
        "model": model,
        "messages": build_cleanup_messages(
            stripped,
            language=language,
            style=style,
            vocabulary=vocabulary,
        ),
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": False,
        "reasoning_budget": 0,
        "chat_template_kwargs": {"enable_thinking": False},
    }

    t0 = time.perf_counter()
    try:
        resp = await http_client.post(
            target,
            json=payload,
            headers=build_router_headers(client_id=agent or "dictation"),
            timeout=max(0.5, float(timeout_seconds)),
        )
        cleanup_ms = max(0, int(round((time.perf_counter() - t0) * 1000.0)))
        if resp.status_code >= 400:
            log.warning(
                "Dictation cleanup backend %s returned HTTP %s; falling back to raw transcript",
                target,
                resp.status_code,
            )
            return stripped, cleanup_ms, True

        data = resp.json()
        content = extract_openai_choice_text(data) if isinstance(data, dict) else ""
        if not content:
            return stripped, cleanup_ms, True

        cleaned = strip_thinking_tags(content)
        if not cleaned:
            return stripped, cleanup_ms, True
        return cleaned, cleanup_ms, False
    except Exception as exc:
        cleanup_ms = max(0, int(round((time.perf_counter() - t0) * 1000.0)))
        log.warning("Dictation cleanup failed (%s); falling back to raw transcript", exc)
        return stripped, cleanup_ms, True


async def run_dictation_pipeline(
    http_client: httpx.AsyncClient,
    *,
    stt_url: str,
    tiny_url: str,
    audio_bytes: bytes,
    filename: str = "audio.wav",
    content_type: str = "audio/wav",
    language: str | None = "auto",
    vocabulary: str | list[str] | None = None,
    style: str | None = "clean",
    stt_model: str = DEFAULT_DICTATION_STT_MODEL,
    reported_stt_model: str = DEFAULT_REPORTED_STT_MODEL,
    cleanup_model: str = DEFAULT_DICTATION_CLEANUP_MODEL,
    cleanup_enabled: bool = True,
    cleanup_timeout_seconds: float = DEFAULT_DICTATION_CLEANUP_TIMEOUT,
    stt_timeout_seconds: float = 300.0,
    agent: str = "dictation",
    default_language: str = "en",
) -> DictationResult:
    """Run full STT -> local-tiny cleanup dictation pipeline."""
    if not audio_bytes:
        raise ValueError("Uploaded audio file is empty")

    norm_lang = normalize_dictation_language(language)
    norm_style = normalize_dictation_style(style)
    vocab_list = parse_vocabulary(vocabulary)
    req_stt_model = (
        stt_model or DEFAULT_DICTATION_STT_MODEL
    ).strip() or DEFAULT_DICTATION_STT_MODEL

    form_data: dict[str, str] = {
        "model": req_stt_model,
        "response_format": "verbose_json",
    }
    if norm_lang != "auto":
        form_data["language"] = norm_lang

    files = {"file": (filename or "audio.wav", audio_bytes, content_type or "audio/wav")}

    t_stt = time.perf_counter()
    stt_resp = await http_client.post(
        stt_url,
        data=form_data,
        files=files,
        headers=build_router_headers(client_id=agent or "dictation"),
        timeout=max(1.0, float(stt_timeout_seconds)),
    )
    stt_ms = max(0, int(round((time.perf_counter() - t_stt) * 1000.0)))
    stt_resp.raise_for_status()

    stt_body = stt_resp.json()
    if not isinstance(stt_body, dict):
        raise RuntimeError("STT backend returned unexpected non-object JSON payload")

    raw_text = str(stt_body.get("text") or "").strip()
    raw_duration = stt_body.get("duration")
    try:
        duration_s = float(raw_duration) if raw_duration is not None else 0.0
    except (TypeError, ValueError):
        duration_s = 0.0

    stt_lang_raw = str(stt_body.get("language") or "").strip().lower()
    if norm_lang != "auto":
        resolved_lang = norm_lang
    elif stt_lang_raw in ("de", "en"):
        resolved_lang = stt_lang_raw
    else:
        resolved_lang = detect_transcript_language(raw_text, default=default_language)

    resolved_stt_model = str(stt_body.get("model") or "").strip()
    if not resolved_stt_model:
        resolved_stt_model = (
            reported_stt_model
            if req_stt_model.lower() == DEFAULT_DICTATION_STT_MODEL
            else req_stt_model
        )

    cleaned_text, cleanup_ms, used_fallback = await cleanup_transcript(
        http_client,
        tiny_url=tiny_url,
        raw_text=raw_text,
        language=resolved_lang,
        style=norm_style,
        vocabulary=vocab_list,
        model=cleanup_model,
        timeout_seconds=cleanup_timeout_seconds,
        agent=agent,
        enabled=cleanup_enabled,
    )

    return DictationResult(
        raw_text=raw_text,
        text=cleaned_text,
        language=resolved_lang,
        duration_s=duration_s,
        stt_ms=stt_ms,
        cleanup_ms=cleanup_ms,
        model_stt=resolved_stt_model,
        model_cleanup=cleanup_model,
        cleanup_fallback=used_fallback,
    )
