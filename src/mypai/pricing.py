"""Single-source-of-truth (SSOT) API-equivalent pricing loader and CLI validator.

Reads ``~/.config/mypai/pricing.yml`` (canonical repo file ``config/pricing.yml``)
using ``yaml.safe_load`` and powers both:

- ``local-router`` ``/v1/models`` per-token pricing dictionaries (replacing hardcoded
  ``PRICING_REGISTRY`` in ``src/mypai/inference/router.py``), and
- ``mypai-gateway`` read-time ``api_equiv_usd`` valuation and staleness/unmapped
  warnings in ``GET /ui/telemetry/summary``.

Never crashes inference or telemetry when the pricing file is missing or malformed;
degrades gracefully with ``load_error`` / ``unmapped=True`` warnings instead.
"""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import ParseResult, urljoin, urlparse

import httpx
import yaml

from mypai.defaults import (
    SYSTEM_MYPAI_SHARE_DIR,
    default_pricing_config_path,
    resolve_gateway_token,
    resolve_gateway_url,
)

MIN_RATE_PER_MILLION = 0.0
MAX_RATE_PER_MILLION = 1000.0
DEFAULT_STALE_AFTER_DAYS = 90
MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_HTTP_REDIRECTS = 3
_ONE_MILLION = Decimal("1000000")

# Common physical local model prefixes mapped cleanly to logical local_services keys
# when callers report a physical model ID without an explicit ``service`` tag.
_LOCAL_MODEL_SERVICE_HINTS: tuple[tuple[str, str], ...] = (
    ("nanbeige*", "tiny"),
    ("*tiny*", "tiny"),
    ("*-fim*", "fim"),
    ("*coder-fim*", "fim"),
    ("*embed*", "embedding"),
    ("*rerank*", "rerank"),
    ("kokoro*", "tts"),
    ("*tts*", "tts"),
    ("parakeet*", "stt"),
    ("whisper*", "stt"),
    ("*stt*", "stt"),
    ("z-image*", "image"),
    ("*flux*", "image"),
    ("qwen3.*", "chat"),
)

HttpGetFn = Callable[[str, float], tuple[int, str]]
HttpPostFn = Callable[[str, dict[str, Any], dict[str, str], float], tuple[int, str]]

_DRIFT_REL_TOLERANCE = 0.05
_USD_PER_M_RE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/|per\s+)?\s*(?:1\s*[mM]|million)\b")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class ModelRate:
    """Per-1M-token USD reference rates for a local service or cloud model."""

    reference: str
    input: float
    cache_read: float = 0.0
    cache_write: float = 0.0
    output: float = 0.0

    def to_router_pricing_dict(self) -> dict[str, str]:
        """Format rates as OpenRouter-style USD-per-token decimal strings."""
        return {
            "prompt": _format_per_token(self.input),
            "completion": _format_per_token(self.output),
            "input_cache_read": _format_per_token(self.cache_read),
            "input_cache_write": _format_per_token(self.cache_write),
        }


@dataclass(frozen=True)
class CloudModelRule:
    """Glob-matched cloud model API-equivalent pricing rule."""

    match: str
    rate: ModelRate


@dataclass(frozen=True)
class PricingConfig:
    """Parsed SSOT ``pricing.yml`` configuration."""

    schema_version: int = 1
    updated_at: str | None = None
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    source_urls: dict[str, str] | None = None
    local_services: dict[str, ModelRate] | None = None
    cloud_models: tuple[CloudModelRule, ...] = ()
    source_path: str | None = None
    load_error: str | None = None

    def services_map(self) -> dict[str, ModelRate]:
        return dict(self.local_services or {})

    def urls_map(self) -> dict[str, str]:
        return dict(self.source_urls or {})


@dataclass(frozen=True)
class PricingValuation:
    """Result of computing API-equivalent USD value for a token usage record."""

    api_equiv_usd: float
    matched_rule: str | None
    reference: str | None
    unmapped: bool
    model_key: str
    rates: ModelRate | None = None


def _format_per_token(rate_per_million: float) -> str:
    """Convert USD-per-1M-tokens into exact per-token decimal string (min 8 decimals)."""
    val = Decimal(str(rate_per_million)) / _ONE_MILLION
    if val == 0:
        return "0.00000000"
    rendered = f"{val.normalize():f}"
    if "." not in rendered:
        return f"{rendered}.00000000"
    whole, frac = rendered.split(".", 1)
    if len(frac) < 8:
        frac = frac.ljust(8, "0")
    return f"{whole}.{frac}"


def _parse_bounded_rate(raw: Any, *, field_name: str, context: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{context}.{field_name} must be numeric")
    val = float(raw)
    if not math.isfinite(val) or not (MIN_RATE_PER_MILLION <= val <= MAX_RATE_PER_MILLION):
        raise ValueError(
            f"{context}.{field_name} ({val}) outside allowed bounds "
            f"[{MIN_RATE_PER_MILLION}, {MAX_RATE_PER_MILLION}]"
        )
    return val


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


def _validate_source_url_static(url: str, *, label: str = "URL") -> ParseResult:
    """Validate that *url* is a public ``https://`` URL with no embedded credentials or private IP literal."""
    cleaned = url.strip()
    if not cleaned or any(ord(c) <= 0x20 or ord(c) == 0x7F for c in cleaned):
        raise ValueError(f"{label} must be a valid https:// URL")
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{label} must be a valid https:// URL")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"{label} must not contain embedded credentials")
    host = parsed.hostname.rstrip(".").lower()
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"{label} host {host!r} is not a public host")
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not _is_public_ip(literal_ip):
        raise ValueError(f"{label} host {host!r} is a non-public IP address")
    return parsed


def _validate_public_https_url(url: str, *, label: str = "URL", resolve_dns: bool = True) -> str:
    """Validate *url* statically and (when *resolve_dns* is True) fail closed on non-public DNS targets."""
    parsed = _validate_source_url_static(url, label=label)
    if not resolve_dns:
        return url.strip()
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port or 443
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if not _is_public_ip(literal_ip):
            raise ValueError(f"{label} host {host!r} is a non-public IP address")
        return url.strip()
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"{label} DNS resolution failed for {host!r}: {exc}") from exc
    if not addr_infos:
        raise ValueError(f"{label} DNS resolution returned no addresses for {host!r}")
    for info in addr_infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise ValueError(
                f"{label} DNS returned unparseable IP {raw_ip!r} for {host!r}"
            ) from exc
        if not _is_public_ip(resolved_ip):
            raise ValueError(f"{label} host {host!r} resolved to non-public IP {resolved_ip}")
    return url.strip()


def _parse_rate_entry(raw: Any, *, context: str) -> ModelRate:
    if not isinstance(raw, Mapping):
        raise ValueError(f"{context} must be a mapping")
    ref = str(raw.get("reference") or "").strip()
    if not ref:
        raise ValueError(f"{context}.reference is required")
    return ModelRate(
        reference=ref,
        input=_parse_bounded_rate(raw.get("input", 0.0), field_name="input", context=context),
        cache_read=_parse_bounded_rate(
            raw.get("cache_read", 0.0), field_name="cache_read", context=context
        ),
        cache_write=_parse_bounded_rate(
            raw.get("cache_write", 0.0), field_name="cache_write", context=context
        ),
        output=_parse_bounded_rate(raw.get("output", 0.0), field_name="output", context=context),
    )


def resolve_pricing_path(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve ``pricing.yml`` deterministically with zero implicit magic.

    Precedence:
    1. Explicit ``path`` argument
    2. ``MYPAI_PRICING_CONFIG`` env var (via ``default_pricing_config_path``)
    3. ``${XDG_CONFIG_HOME:-~/.config}/mypai/pricing.yml`` if present
    4. ``/usr/share/mypai/pricing.yml`` (system-package mode) if present
    5. Default ``${XDG_CONFIG_HOME:-~/.config}/mypai/pricing.yml``
    """
    if path is not None:
        return Path(path).expanduser()
    primary = default_pricing_config_path(env=env)
    if primary.is_file():
        return primary
    if env is None or not (env.get("MYPAI_PRICING_CONFIG") or "").strip():
        system_candidate = SYSTEM_MYPAI_SHARE_DIR / "pricing.yml"
        if system_candidate.is_file():
            return system_candidate
    return primary


def load_pricing(
    path: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> PricingConfig:
    """Safely load and validate ``pricing.yml``; never raises on missing/bad config."""
    resolved = resolve_pricing_path(path, env=env)
    if not resolved.is_file():
        return PricingConfig(
            source_path=str(resolved),
            load_error=f"pricing.yml not found at {resolved}",
        )
    try:
        raw_text = resolved.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
    except (OSError, yaml.YAMLError) as exc:
        return PricingConfig(
            source_path=str(resolved),
            load_error=f"failed to parse {resolved}: {exc}",
        )

    if not isinstance(data, Mapping):
        return PricingConfig(
            source_path=str(resolved),
            load_error=f"pricing.yml root must be a YAML mapping ({resolved})",
        )

    try:
        schema_version = int(data.get("schema_version", 1))
        if schema_version != 1:
            raise ValueError(f"unsupported schema_version={schema_version} (expected 1)")

        updated_at_raw = data.get("updated_at")
        updated_at = str(updated_at_raw).strip() if updated_at_raw is not None else None
        if updated_at:
            date.fromisoformat(updated_at)

        stale_after_days = int(data.get("stale_after_days", DEFAULT_STALE_AFTER_DAYS))
        if stale_after_days < 1 or stale_after_days > 3650:
            raise ValueError("stale_after_days must be between 1 and 3650")

        raw_urls = data.get("source_urls") or {}
        if not isinstance(raw_urls, Mapping):
            raise ValueError("source_urls must be a mapping")
        source_urls: dict[str, str] = {}
        for key, url_val in raw_urls.items():
            url_str = str(url_val).strip()
            _validate_source_url_static(url_str, label=f"source_urls.{key}")
            source_urls[str(key).strip()] = url_str

        raw_local = data.get("local_services") or {}
        if not isinstance(raw_local, Mapping):
            raise ValueError("local_services must be a mapping")
        local_services: dict[str, ModelRate] = {}
        for svc_name, entry in raw_local.items():
            svc_key = str(svc_name).strip().lower()
            if not svc_key:
                continue
            local_services[svc_key] = _parse_rate_entry(entry, context=f"local_services.{svc_key}")

        raw_cloud = data.get("cloud_models") or []
        if not isinstance(raw_cloud, list):
            raise ValueError("cloud_models must be a list")
        cloud_rules: list[CloudModelRule] = []
        for idx, entry in enumerate(raw_cloud):
            if not isinstance(entry, Mapping):
                raise ValueError(f"cloud_models[{idx}] must be a mapping")
            pattern = str(entry.get("match") or "").strip().lower()
            if not pattern:
                raise ValueError(f"cloud_models[{idx}].match is required")
            cloud_rules.append(
                CloudModelRule(
                    match=pattern,
                    rate=_parse_rate_entry(entry, context=f"cloud_models[{idx}]"),
                )
            )
    except (TypeError, ValueError) as exc:
        return PricingConfig(
            source_path=str(resolved),
            load_error=f"invalid pricing.yml ({resolved}): {exc}",
        )

    return PricingConfig(
        schema_version=schema_version,
        updated_at=updated_at,
        stale_after_days=stale_after_days,
        source_urls=source_urls,
        local_services=local_services,
        cloud_models=tuple(cloud_rules),
        source_path=str(resolved),
        load_error=None,
    )


def is_pricing_stale(
    config: PricingConfig,
    *,
    today: date | None = None,
) -> tuple[bool, int | None]:
    """Return ``(is_stale, age_days)`` based on ``updated_at`` and ``stale_after_days``."""
    if not config.updated_at:
        return True, None
    try:
        updated = date.fromisoformat(config.updated_at)
    except ValueError:
        return True, None
    ref_day = today or date.today()
    age_days = (ref_day - updated).days
    return age_days > config.stale_after_days, age_days


def normalize_pricing_model(model: str | None) -> str:
    """Normalize provider prefixes such as ``llama.cpp/<model>`` into canonical lowercase keys."""
    raw = (model or "").strip().lower()
    if not raw:
        return ""
    for prefix in (
        "llama.cpp/",
        "local-router/",
        "google/",
        "gemini/",
        "openai/",
        "deepseek/",
        "anthropic/",
    ):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    return raw.strip()


def _match_local_service_rate(
    config: PricingConfig,
    *,
    service: str | None,
    normalized_model: str,
) -> tuple[str | None, ModelRate | None]:
    services = config.services_map()
    if service:
        svc_key = service.strip().lower()
        if svc_key in services:
            return f"local:{svc_key}", services[svc_key]
    if normalized_model and normalized_model in services:
        return f"local:{normalized_model}", services[normalized_model]
    if normalized_model:
        for pattern, hinted_svc in _LOCAL_MODEL_SERVICE_HINTS:
            if fnmatch.fnmatchcase(normalized_model, pattern) and hinted_svc in services:
                return f"local:{hinted_svc}", services[hinted_svc]
    return None, None


def _match_cloud_model_rate(
    config: PricingConfig,
    *,
    normalized_model: str,
) -> tuple[str | None, ModelRate | None]:
    if not normalized_model:
        return None, None
    for rule in config.cloud_models:
        if fnmatch.fnmatchcase(normalized_model, rule.match):
            return f"cloud:{rule.match}", rule.rate
    return None, None


def price_tokens(
    *,
    lane: str | None = None,
    model: str | None = None,
    service: str | None = None,
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    cache_write_tokens: int = 0,
    config: PricingConfig | None = None,
) -> PricingValuation:
    """Compute API-equivalent USD valuation for token counts using SSOT ``pricing.yml``."""
    cfg = config if config is not None else load_pricing()
    norm_lane = (lane or "").strip().lower()
    norm_model = normalize_pricing_model(model)
    model_key = norm_model or (service or "").strip().lower() or "unknown"

    matched_rule: str | None = None
    rate: ModelRate | None = None

    if norm_lane == "local":
        matched_rule, rate = _match_local_service_rate(
            cfg, service=service, normalized_model=norm_model
        )
    elif norm_lane == "cloud":
        matched_rule, rate = _match_cloud_model_rate(cfg, normalized_model=norm_model)
    else:
        matched_rule, rate = _match_cloud_model_rate(cfg, normalized_model=norm_model)
        if rate is None:
            matched_rule, rate = _match_local_service_rate(
                cfg, service=service, normalized_model=norm_model
            )

    if rate is None:
        return PricingValuation(
            api_equiv_usd=0.0,
            matched_rule=None,
            reference=None,
            unmapped=True,
            model_key=model_key,
            rates=None,
        )

    eff_in = max(0, int(input_tokens))
    eff_cached = max(0, int(cached_input_tokens))
    uncached_in = max(0, eff_in - eff_cached)
    eff_out = max(0, int(output_tokens))
    eff_write = max(0, int(cache_write_tokens))

    usd = (
        (uncached_in * rate.input)
        + (eff_cached * rate.cache_read)
        + (eff_write * rate.cache_write)
        + (eff_out * rate.output)
    ) / 1_000_000.0
    return PricingValuation(
        api_equiv_usd=round(usd, 6),
        matched_rule=matched_rule,
        reference=rate.reference,
        unmapped=False,
        model_key=model_key,
        rates=rate,
    )


def router_pricing_dict(
    service: str,
    *,
    config: PricingConfig | None = None,
) -> dict[str, str]:
    """Return OpenRouter-compatible per-token string pricing dict for *service*."""
    cfg = config if config is not None else load_pricing()
    rate = cfg.services_map().get(service.strip().lower())
    if rate is None:
        return {
            "prompt": "0.00000000",
            "completion": "0.00000000",
            "input_cache_read": "0.00000000",
            "input_cache_write": "0.00000000",
        }
    return rate.to_router_pricing_dict()


def _default_http_get(
    url: str,
    timeout_s: float,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[int, str]:
    current_url = url.strip()
    with httpx.Client(timeout=timeout_s, follow_redirects=False, transport=transport) as client:
        for hop in range(MAX_HTTP_REDIRECTS + 1):
            _validate_public_https_url(current_url, resolve_dns=True)
            with client.stream("GET", current_url) as resp:
                status = int(resp.status_code)
                if status in (301, 302, 303, 307, 308):
                    location = (resp.headers.get("location") or "").strip()
                    if not location:
                        return status, ""
                    if hop >= MAX_HTTP_REDIRECTS:
                        raise ValueError(f"exceeded max redirects ({MAX_HTTP_REDIRECTS})")
                    current_url = urljoin(current_url, location)
                    continue
                content_length = (resp.headers.get("content-length") or "").strip()
                if content_length.isdigit() and int(content_length) > MAX_HTTP_RESPONSE_BYTES:
                    raise ValueError(
                        f"response Content-Length exceeds max size ({MAX_HTTP_RESPONSE_BYTES} bytes)"
                    )
                chunks: list[bytes] = []
                total_bytes = 0
                for chunk in resp.iter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > MAX_HTTP_RESPONSE_BYTES:
                        raise ValueError(
                            f"response body exceeds max size ({MAX_HTTP_RESPONSE_BYTES} bytes)"
                        )
                    chunks.append(chunk)
                encoding = resp.encoding or "utf-8"
                body = b"".join(chunks).decode(encoding, errors="replace")
                return status, body
    raise ValueError(f"exceeded max redirects ({MAX_HTTP_REDIRECTS})")


def _default_http_post(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
) -> tuple[int, str]:
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.post(url, json=payload, headers=headers)
    return int(resp.status_code), resp.text


def _strip_html_text(raw: str) -> str:
    return " ".join(_HTML_TAG_RE.sub(" ", raw).split())


def _is_valid_bounded_rate(val: float) -> bool:
    return math.isfinite(val) and MIN_RATE_PER_MILLION <= val <= MAX_RATE_PER_MILLION


def extract_vendor_candidate_rates(source_name: str, body: str) -> dict[str, dict[str, float]]:
    """Conservatively parse bounded USD-per-1M-token rates from public vendor docs.

    Validates every extracted rate against ``[0, 1000]`` and returns an empty dict
    when the page structure does not clearly match expected pricing tables.
    """
    text = _strip_html_text(body)
    if not text:
        return {}
    found: dict[str, dict[str, float]] = {}

    def _capture_pair(section_re: str, target_key: str) -> None:
        match = re.search(section_re, text, flags=re.IGNORECASE)
        if not match:
            return
        window = text[match.start() : match.start() + 400]
        rates = [float(m.group(1)) for m in _USD_PER_M_RE.finditer(window)]
        bounded = [r for r in rates if _is_valid_bounded_rate(r)]
        if len(bounded) >= 2:
            found[target_key] = {"input": bounded[0], "output": bounded[1]}

    low_name = source_name.strip().lower()
    if "gemini" in low_name:
        _capture_pair(r"gemini[- ]?(?:2\.5|3|4)?[- ]?pro\b", "gemini-pro-api")
        _capture_pair(r"gemini[- ]?(?:2\.5|3|4)?[- ]?flash[- ]?lite\b", "gemini-flash-lite-api")
        _capture_pair(r"gemini[- ]?(?:2\.5|3|4)?[- ]?flash\b(?!\s*[- ]?lite)", "gemini-flash-api")
    elif "deepseek" in low_name:
        _capture_pair(r"deepseek[- ]?(?:chat|flash|v[34])\b", "deepseek-flash")
    return found


def detect_pricing_drift(
    config: PricingConfig,
    extracted_by_reference: Mapping[str, Mapping[str, float]],
    *,
    rel_tolerance: float = _DRIFT_REL_TOLERANCE,
) -> list[dict[str, Any]]:
    """Compare validated vendor candidate rates against *config* and return material drifts."""
    drifts: list[dict[str, Any]] = []
    seen_refs: set[tuple[str, str]] = set()

    def _compare(scope: str, key: str, rate: ModelRate) -> None:
        cand = extracted_by_reference.get(rate.reference)
        if not cand or (scope, key) in seen_refs:
            return
        seen_refs.add((scope, key))
        for field_name in ("input", "output"):
            if field_name not in cand:
                continue
            new_val = float(cand[field_name])
            if not _is_valid_bounded_rate(new_val):
                continue
            old_val = float(getattr(rate, field_name))
            denom = max(old_val, 0.01)
            rel_diff = abs(new_val - old_val) / denom
            if rel_diff > rel_tolerance:
                drifts.append(
                    {
                        "scope": scope,
                        "key": key,
                        "reference": rate.reference,
                        "field": field_name,
                        "current": old_val,
                        "observed": new_val,
                    }
                )

    for svc_key, svc_rate in config.services_map().items():
        _compare("local_services", svc_key, svc_rate)
    for rule in config.cloud_models:
        _compare("cloud_models", rule.match, rule.rate)
    return drifts


def build_proposed_pricing_diff(
    config: PricingConfig,
    *,
    drifts: Sequence[Mapping[str, Any]],
    stale: bool,
    today: date | None = None,
) -> str:
    """Render a read-only unified YAML diff proposal (never writes to ``pricing.yml``)."""
    if not drifts and not stale:
        return ""
    if not config.source_path:
        return ""
    src_path = Path(config.source_path)
    if not src_path.is_file():
        return ""
    try:
        original_text = src_path.read_text(encoding="utf-8")
    except OSError:
        return ""

    ref_day = (today or date.today()).isoformat()
    proposed_lines = original_text.splitlines()
    updated_lines: list[str] = []
    for line in proposed_lines:
        if line.strip().startswith("updated_at:"):
            updated_lines.append(f'updated_at: "{ref_day}"')
        else:
            updated_lines.append(line)

    if drifts:
        updated_lines.append("# Proposed rate updates detected from public vendor pricing pages:")
        for item in drifts:
            updated_lines.append(
                f"# - {item['scope']}.{item['key']}.{item['field']} "
                f"({item['reference']}): {item['current']} -> {item['observed']}"
            )

    diff = difflib.unified_diff(
        proposed_lines,
        updated_lines,
        fromfile="config/pricing.yml",
        tofile="config/pricing.yml (proposed)",
        lineterm="",
    )
    return "\n".join(diff)


def check_pricing(
    *,
    path: Path | str | None = None,
    fetch: bool = False,
    today: date | None = None,
    env: Mapping[str, str] | None = None,
    http_get: HttpGetFn = _default_http_get,
) -> dict[str, Any]:
    """Validate SSOT ``pricing.yml``, staleness, and optional read-only source URL checks."""
    cfg = load_pricing(path, env=env)
    stale, age_days = is_pricing_stale(cfg, today=today)
    fetch_results: dict[str, dict[str, Any]] = {}
    fetch_errors: list[str] = []
    extracted_rates: dict[str, dict[str, float]] = {}

    if fetch and cfg.load_error is None:
        for name, url in cfg.urls_map().items():
            try:
                _validate_source_url_static(url, label=f"source_urls.{name}")
            except ValueError as exc:
                fetch_errors.append(f"{name}: {exc}")
                continue
            try:
                status_code, body = http_get(url, 15.0)
                reachable = 200 <= status_code < 400
                fetch_results[name] = {
                    "url": url,
                    "status_code": status_code,
                    "reachable": reachable,
                    "bytes": len(body.encode("utf-8", errors="ignore")),
                }
                if not reachable:
                    fetch_errors.append(f"{name}: HTTP {status_code}")
                else:
                    extracted_rates.update(extract_vendor_candidate_rates(name, body))
            except Exception as exc:
                fetch_results[name] = {
                    "url": url,
                    "status_code": None,
                    "reachable": False,
                    "error": str(exc)[:200],
                }
                fetch_errors.append(f"{name}: {str(exc)[:200]}")

    drifts = detect_pricing_drift(cfg, extracted_rates) if cfg.load_error is None else []
    proposed_diff = build_proposed_pricing_diff(cfg, drifts=drifts, stale=stale, today=today)
    ok = cfg.load_error is None and not stale and not fetch_errors and not drifts
    needs_review = bool(stale or drifts or fetch_errors or cfg.load_error is not None)
    return {
        "ok": ok,
        "needs_review": needs_review,
        "source_path": cfg.source_path,
        "load_error": cfg.load_error,
        "schema_version": cfg.schema_version,
        "updated_at": cfg.updated_at,
        "age_days": age_days,
        "stale_after_days": cfg.stale_after_days,
        "stale": stale,
        "local_services_count": len(cfg.services_map()),
        "cloud_models_count": len(cfg.cloud_models),
        "fetched": fetch,
        "sources": fetch_results,
        "drift": drifts,
        "proposed_diff": proposed_diff,
        "errors": [*([] if cfg.load_error is None else [cfg.load_error]), *fetch_errors],
    }


def report_pricing_check_to_gateway(
    result: Mapping[str, Any],
    *,
    gateway_url: str | None = None,
    gateway_token: str | None = None,
    env: Mapping[str, str] | None = None,
    http_post: HttpPostFn = _default_http_post,
) -> dict[str, Any]:
    """Idempotently file a ``non_private`` Work Board ``ideas`` card (or inform fallback) on drift/staleness."""
    if not result.get("needs_review"):
        return {"reported": False, "action": "noop"}

    source_env = os.environ if env is None else env
    base_url = resolve_gateway_url(gateway_url, env=source_env).rstrip("/")
    token = (
        gateway_token.strip()
        if gateway_token is not None
        else resolve_gateway_token(env=source_env)
    )
    if not token:
        return {"reported": False, "action": "skipped_no_token"}

    reasons: list[str] = []
    if result.get("load_error"):
        reasons.append(f"load error: {result['load_error']}")
    if result.get("stale"):
        reasons.append(
            f"pricing.yml stale (updated_at={result.get('updated_at')}, "
            f"age_days={result.get('age_days')} > {result.get('stale_after_days')}d)"
        )
    drifts = list(result.get("drift") or [])
    if drifts:
        reasons.append(f"{len(drifts)} vendor rate drift(s) detected")
    fetch_errs = [e for e in (result.get("errors") or []) if e != result.get("load_error")]
    if fetch_errs:
        reasons.append(f"source fetch issue(s): {', '.join(str(e) for e in fetch_errs)}")

    digest_input = json.dumps(
        {
            "updated_at": result.get("updated_at"),
            "stale": bool(result.get("stale")),
            "drift": drifts,
            "errors": list(result.get("errors") or []),
        },
        sort_keys=True,
    ).encode("utf-8")
    fingerprint = hashlib.sha256(digest_input).hexdigest()[:12]
    idempotency_key = f"pricing-check:{result.get('updated_at') or 'missing'}:{fingerprint}"

    desc_lines = [
        "Monthly SSOT `config/pricing.yml` check flagged updates for Principal review "
        "(read-only check; `config/pricing.yml` was NOT auto-modified).",
        "",
        "Findings:",
        *[f"- {reason}" for reason in reasons],
    ]
    proposed_diff = str(result.get("proposed_diff") or "").strip()
    if proposed_diff:
        desc_lines.extend(["", "Proposed diff:", "```diff", proposed_diff[:6000], "```"])
    description = "\n".join(desc_lines)

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    card_payload: dict[str, Any] = {
        "title": "Review SSOT config/pricing.yml rate drift / staleness",
        "description": description,
        "source": "lifeos",
        "privacy_scope": "non_private",
        "status": "ideas",
        "risk_level": "low",
        "idempotency_key": idempotency_key,
        "metadata": {
            "workflow": "pricing-check",
            "updated_at": result.get("updated_at"),
            "stale": bool(result.get("stale")),
            "drift_count": len(drifts),
        },
    }
    try:
        status_code, body = http_post(f"{base_url}/v1/board/cards", card_payload, headers, 10.0)
        if 200 <= status_code < 300:
            return {"reported": True, "action": "board_card", "status_code": status_code}
    except Exception:
        body = ""
        status_code = 0

    inform_payload: dict[str, Any] = {
        "source": "workflow:pricing-check",
        "caller_type": "workflow",
        "tier": "info",
        "urgency": "low",
        "title": "SSOT pricing.yml check needs review",
        "body": description[:4000],
        "idempotency_key": idempotency_key,
    }
    try:
        inf_code, _inf_body = http_post(f"{base_url}/v1/informs", inform_payload, headers, 10.0)
        if 200 <= inf_code < 300:
            return {"reported": True, "action": "principal_inform", "status_code": inf_code}
        return {
            "reported": False,
            "action": "failed",
            "board_status": status_code,
            "inform_status": inf_code,
            "detail": body[:200],
        }
    except Exception as exc:
        return {"reported": False, "action": "failed", "detail": str(exc)[:200]}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mypai.pricing",
        description="Validate SSOT MyPAI pricing.yml and check freshness/source URLs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="Validate pricing.yml schema, bounds, and freshness")
    p_check.add_argument("--config", default=None, help="Explicit path to pricing.yml")
    p_check.add_argument(
        "--fetch",
        action="store_true",
        help="Perform read-only HTTPS reachability & rate drift checks against declared source_urls",
    )
    p_check.add_argument(
        "--report-gateway",
        action="store_true",
        help="Idempotently file a non_private Work Board ideas card (or inform) on drift/staleness",
    )
    p_check.add_argument(
        "--gateway-url",
        default=None,
        help="Explicit Principal Gateway base URL for --report-gateway",
    )
    p_check.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    http_get: HttpGetFn = _default_http_get,
    http_post: HttpPostFn = _default_http_post,
) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.command == "check":
        res = check_pricing(
            path=args.config,
            fetch=bool(args.fetch),
            env=env,
            http_get=http_get,
        )
        if args.report_gateway and res.get("needs_review"):
            res["report"] = report_pricing_check_to_gateway(
                res,
                gateway_url=args.gateway_url,
                env=env,
                http_post=http_post,
            )
        if args.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            status = "OK" if res["ok"] else "WARN/FAIL"
            print(
                f"pricing check [{status}] path={res['source_path']} "
                f"updated_at={res['updated_at']} age_days={res['age_days']} "
                f"stale={res['stale']} drift={len(res['drift'])} "
                f"local={res['local_services_count']} cloud={res['cloud_models_count']}"
            )
            for err in res["errors"]:
                print(f"  - {err}")
        if args.report_gateway and res.get("load_error") is None:
            report = res.get("report")
            if res["ok"] or (isinstance(report, dict) and report.get("reported")):
                return 0
        return 0 if res["ok"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
