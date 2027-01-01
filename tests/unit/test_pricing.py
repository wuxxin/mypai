"""Unit tests for SSOT ``config/pricing.yml``, ``mypai.pricing``, and Phase 20 M0 schemas."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from mypai import pricing
from mypai.gateway.schemas import SessionSteerRequest, SlashCommandSpec
from mypai.inference import router as local_router

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CANONICAL_PRICING_YML = REPO_ROOT / "config" / "pricing.yml"
PRICING_CHECK_DAG = REPO_ROOT / "config" / "workflows" / "dags" / "pricing-check.yaml"

EXPECTED_LOCAL_ROUTER_RATES: dict[str, dict[str, str]] = {
    "chat": {
        "prompt": "0.00000030",
        "completion": "0.00000120",
        "input_cache_read": "0.000000006",
        "input_cache_write": "0.00000000",
    },
    "tiny": {
        "prompt": "0.00000005",
        "completion": "0.00000015",
        "input_cache_read": "0.000000001",
        "input_cache_write": "0.00000000",
    },
    "fim": {
        "prompt": "0.00000003",
        "completion": "0.00000010",
        "input_cache_read": "0.000000001",
        "input_cache_write": "0.00000000",
    },
    "embedding": {
        "prompt": "0.00000015",
        "completion": "0.00000000",
        "input_cache_read": "0.00000000",
        "input_cache_write": "0.00000000",
    },
    "rerank": {
        "prompt": "0.00000015",
        "completion": "0.00000000",
        "input_cache_read": "0.00000000",
        "input_cache_write": "0.00000000",
    },
    "image": {
        "prompt": "0.00000050",
        "completion": "0.00006000",
        "input_cache_read": "0.00000000",
        "input_cache_write": "0.00000000",
    },
    "tts": {
        "prompt": "0.00000100",
        "completion": "0.00002000",
        "input_cache_read": "0.00000000",
        "input_cache_write": "0.00000000",
    },
    "stt": {
        "prompt": "0.00000000",
        "completion": "0.00003000",
        "input_cache_read": "0.00000000",
        "input_cache_write": "0.00000000",
    },
}


def test_canonical_pricing_yml_loads_and_router_reads_ssot_without_hardcoded_registry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Phase 20 §6 purge gate: hardcoded PRICING_REGISTRY must be deleted from router.py
    assert not hasattr(local_router, "PRICING_REGISTRY")

    cfg = pricing.load_pricing(CANONICAL_PRICING_YML)
    assert cfg.load_error is None
    assert cfg.schema_version == 1
    assert cfg.updated_at == "2026-12-24"
    assert cfg.stale_after_days == 90
    assert set(cfg.services_map().keys()) == set(EXPECTED_LOCAL_ROUTER_RATES.keys())

    monkeypatch.setenv("MYPAI_PRICING_CONFIG", str(CANONICAL_PRICING_YML))
    for service, expected_dict in EXPECTED_LOCAL_ROUTER_RATES.items():
        actual = local_router._get_service_pricing(service)
        assert actual is not None
        for field_name, exp_str in expected_dict.items():
            assert float(actual[field_name]) == pytest.approx(float(exp_str)), (
                f"mismatch on {service}.{field_name}: {actual[field_name]} != {exp_str}"
            )

    # Custom pricing.yml via MYPAI_PRICING_CONFIG takes effect dynamically in router.py
    custom_yml = tmp_path / "custom-pricing.yml"
    custom_yml.write_text(
        """
schema_version: 1
updated_at: "2026-12-24"
local_services:
  chat: { reference: "custom-ref", input: 2.50, cache_read: 0.25, cache_write: 0.0, output: 8.00 }
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("MYPAI_PRICING_CONFIG", str(custom_yml))
    custom_rate = local_router._get_service_pricing("chat")
    assert custom_rate is not None
    assert float(custom_rate["prompt"]) == pytest.approx(2.50 / 1_000_000)
    assert float(custom_rate["completion"]) == pytest.approx(8.00 / 1_000_000)
    assert local_router._get_service_pricing("tiny") is None


def test_price_tokens_local_and_cloud_and_prefix_normalization() -> None:
    cfg = pricing.load_pricing(CANONICAL_PRICING_YML)

    # Local chat with llama.cpp/ prefix normalization and cached tokens
    val_local = pricing.price_tokens(
        lane="local",
        model="llama.cpp/chat",
        input_tokens=1_000_000,
        cached_input_tokens=500_000,
        output_tokens=250_000,
        config=cfg,
    )
    assert not val_local.unmapped
    assert val_local.matched_rule == "local:chat"
    assert val_local.reference == "deepseek-flash"
    # 500k uncached * 0.30/1M + 500k cached * 0.006/1M + 250k out * 1.20/1M = 0.15 + 0.003 + 0.30 = 0.453
    assert val_local.api_equiv_usd == pytest.approx(0.453)

    # Physical local model hint (nanbeige4.3-3b -> tiny)
    val_tiny = pricing.price_tokens(
        lane="local",
        model="llama.cpp/nanbeige4.3-3b",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        config=cfg,
    )
    assert not val_tiny.unmapped
    assert val_tiny.matched_rule == "local:tiny"
    assert val_tiny.api_equiv_usd == pytest.approx(0.20)

    # Cloud glob match (gemini-4-neon-high -> gemini-4-neon*)
    val_cloud = pricing.price_tokens(
        lane="cloud",
        model="google/gemini-4-neon-high",
        input_tokens=1_000_000,
        cached_input_tokens=400_000,
        output_tokens=100_000,
        config=cfg,
    )
    assert not val_cloud.unmapped
    assert val_cloud.matched_rule == "cloud:gemini-4-neon*"
    # 600k * 1.25/1M + 400k * 0.3125/1M + 100k * 10.0/1M = 0.75 + 0.125 + 1.0 = 1.875
    assert val_cloud.api_equiv_usd == pytest.approx(1.875)

    # Unmapped model degrades cleanly with $0.00 + unmapped=True
    val_unknown = pricing.price_tokens(
        lane="cloud",
        model="mystery-model-x",
        input_tokens=100_000,
        output_tokens=10_000,
        config=cfg,
    )
    assert val_unknown.unmapped is True
    assert val_unknown.api_equiv_usd == 0.0
    assert val_unknown.model_key == "mystery-model-x"


def test_pricing_degrades_gracefully_on_missing_or_invalid_yaml(tmp_path: Path) -> None:
    missing = pricing.load_pricing(tmp_path / "does-not-exist.yml")
    assert missing.load_error is not None
    assert pricing.router_pricing_dict("chat", config=missing)["prompt"] == "0.00000000"

    bad_bounds = tmp_path / "bad.yml"
    bad_bounds.write_text(
        """
schema_version: 1
updated_at: "2026-12-24"
local_services:
  chat: { reference: "bad", input: 9999.0, output: 1.0 }
""",
        encoding="utf-8",
    )
    bad_cfg = pricing.load_pricing(bad_bounds)
    assert bad_cfg.load_error is not None
    assert "outside allowed bounds" in bad_cfg.load_error

    bad_url = tmp_path / "bad_url.yml"
    bad_url.write_text(
        """
schema_version: 1
updated_at: "2026-12-24"
source_urls:
  evil: "http://127.0.0.1/pricing"
""",
        encoding="utf-8",
    )
    assert pricing.load_pricing(bad_url).load_error is not None


def test_pricing_staleness_and_cli_check_fetch(capsys: pytest.CaptureFixture[str]) -> None:
    cfg = pricing.load_pricing(CANONICAL_PRICING_YML)
    stale_fresh, age_fresh = pricing.is_pricing_stale(cfg, today=date(2027, 1, 15))
    assert stale_fresh is False
    assert age_fresh == 22

    stale_old, age_old = pricing.is_pricing_stale(cfg, today=date(2027, 5, 1))
    assert stale_old is True
    assert age_old is not None and age_old > 90

    seen_urls: list[str] = []

    def fake_get(url: str, timeout_s: float) -> tuple[int, str]:
        assert timeout_s > 0
        seen_urls.append(url)
        return 200, "<html>pricing</html>"

    res = pricing.check_pricing(
        path=CANONICAL_PRICING_YML,
        fetch=True,
        today=date(2027, 1, 10),
        http_get=fake_get,
    )
    assert res["ok"] is True
    assert len(seen_urls) == 2
    assert all(u.startswith("https://") for u in seen_urls)

    rc = pricing.main(
        ["check", "--config", str(CANONICAL_PRICING_YML), "--json"],
    )
    assert rc in (0, 1)
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["local_services_count"] == 8
    assert payload["cloud_models_count"] >= 6


def test_shared_slash_command_and_steer_schemas() -> None:
    spec = SlashCommandSpec(
        name="/steer",
        aliases=["/s"],
        usage="/steer <target> <msg>",
        summary="Send a live steer message to a steerable session or peer.",
        category="Sessions",
        surfaces=["signal", "ui", "tty"],
    )
    assert spec.name == "/steer"
    assert spec.aliases == ["/s"]

    with pytest.raises(ValidationError):
        SlashCommandSpec(
            name="steer",
            usage="/steer <target> <msg>",
            summary="missing leading slash",
            category="Sessions",
        )

    steer = SessionSteerRequest(target="  session:lifeos-ops  ", message="  focus on PIM  ")
    assert steer.target == "session:lifeos-ops"
    assert steer.message == "focus on PIM"
    assert steer.mode == "steer"

    follow = SessionSteerRequest(target="pid:4123", message="next step", mode="follow_up")
    assert follow.mode == "follow_up"

    with pytest.raises(ValidationError):
        SessionSteerRequest(target="   ", message="hello")
    with pytest.raises(ValidationError):
        SessionSteerRequest(target="session:lifeos-ops", message="   ")


def test_pricing_drift_detection_never_overwrites_and_reports_idempotent_board_card(
    tmp_path: Path,
) -> None:
    copy_yml = tmp_path / "pricing.yml"
    original_text = CANONICAL_PRICING_YML.read_text(encoding="utf-8")
    copy_yml.write_text(original_text, encoding="utf-8")

    def fake_drifted_get(url: str, _timeout_s: float) -> tuple[int, str]:
        if "gemini" in url:
            return (
                200,
                "<p>Gemini 4 Pro pricing: $2.00 / 1M input tokens, $15.00 / 1M output tokens. "
                "Bogus out-of-bounds $99999 / 1M ignored.</p>",
            )
        return 200, "<p>DeepSeek Flash: $0.30 / 1M input, $1.20 / 1M output.</p>"

    res = pricing.check_pricing(
        path=copy_yml,
        fetch=True,
        today=date(2027, 1, 10),
        http_get=fake_drifted_get,
    )
    # Must NEVER auto-overwrite pricing.yml
    assert copy_yml.read_text(encoding="utf-8") == original_text
    assert res["ok"] is False
    assert res["needs_review"] is True
    assert any(d["reference"] == "gemini-pro-api" and d["observed"] == 2.0 for d in res["drift"])
    assert "--- config/pricing.yml" in res["proposed_diff"]
    assert "gemini-pro-api" in res["proposed_diff"]

    posted: list[tuple[str, dict[str, object], dict[str, str]]] = []

    def fake_post(
        url: str,
        payload: dict[str, object],
        headers: dict[str, str],
        _timeout_s: float,
    ) -> tuple[int, str]:
        posted.append((url, dict(payload), dict(headers)))
        return 200, '{"ok": true}'

    rep1 = pricing.report_pricing_check_to_gateway(
        res,
        gateway_url="http://127.0.0.1:22085",
        gateway_token="tok-pricing",
        http_post=fake_post,
    )
    rep2 = pricing.report_pricing_check_to_gateway(
        res,
        gateway_url="http://127.0.0.1:22085",
        gateway_token="tok-pricing",
        http_post=fake_post,
    )
    assert rep1["reported"] is True and rep1["action"] == "board_card"
    assert rep2["reported"] is True and rep2["action"] == "board_card"
    assert posted[0][0] == "http://127.0.0.1:22085/v1/board/cards"
    assert posted[0][1]["privacy_scope"] == "non_private"
    assert posted[0][1]["status"] == "ideas"
    assert posted[0][1]["source"] == "lifeos"
    assert posted[0][1]["idempotency_key"] == posted[1][1]["idempotency_key"]

    # When board endpoint fails, falls back to /v1/informs
    fallback_posts: list[str] = []

    def fake_fallback_post(
        url: str,
        _payload: dict[str, object],
        _headers: dict[str, str],
        _timeout_s: float,
    ) -> tuple[int, str]:
        fallback_posts.append(url)
        return (503, "down") if url.endswith("/v1/board/cards") else (200, '{"ok": true}')

    rep_fb = pricing.report_pricing_check_to_gateway(
        res,
        gateway_url="http://127.0.0.1:22085",
        gateway_token="tok-pricing",
        http_post=fake_fallback_post,
    )
    assert rep_fb["reported"] is True and rep_fb["action"] == "principal_inform"
    assert fallback_posts == [
        "http://127.0.0.1:22085/v1/board/cards",
        "http://127.0.0.1:22085/v1/informs",
    ]


def test_pricing_check_dag_contract() -> None:
    import yaml

    assert PRICING_CHECK_DAG.is_file()
    doc = yaml.safe_load(PRICING_CHECK_DAG.read_text(encoding="utf-8"))
    assert doc["queue"] == "cron-local"
    assert doc["schedule"] == "0 9 1 * *"
    assert len(doc["steps"]) == 1
    run_cmd = doc["steps"][0]["run"]
    assert "python3 -m mypai.pricing check --fetch" in run_cmd
    assert "--report-gateway" in run_cmd


def test_pricing_rejects_nan_and_inf_rates(tmp_path: Path) -> None:
    """P2-2: YAML .nan / .inf / -.inf rates must fail closed in _parse_bounded_rate and _is_valid_bounded_rate."""
    assert pricing._is_valid_bounded_rate(float("nan")) is False
    assert pricing._is_valid_bounded_rate(float("inf")) is False
    assert pricing._is_valid_bounded_rate(float("-inf")) is False
    assert pricing._is_valid_bounded_rate(0.0) is True
    assert pricing._is_valid_bounded_rate(1000.0) is True

    for bad_scalar in (".nan", ".inf", "-.inf"):
        bad_file = tmp_path / f"bad_{bad_scalar.replace('.', '').replace('-', 'neg')}.yml"
        bad_file.write_text(
            f"""
schema_version: 1
updated_at: "2026-12-24"
local_services:
  chat: {{ reference: "bad", input: {bad_scalar}, output: 1.0 }}
""",
            encoding="utf-8",
        )
        cfg = pricing.load_pricing(bad_file)
        assert cfg.load_error is not None, f"Expected load_error for {bad_scalar}"
        assert "outside allowed bounds" in cfg.load_error

    bad_cloud = tmp_path / "bad_cloud_nan.yml"
    bad_cloud.write_text(
        """
schema_version: 1
updated_at: "2026-12-24"
cloud_models:
  - match: "gemini-*"
    reference: "bad-cloud"
    input: 1.0
    output: .nan
""",
        encoding="utf-8",
    )
    cfg_cloud = pricing.load_pricing(bad_cloud)
    assert cfg_cloud.load_error is not None
    assert "outside allowed bounds" in cfg_cloud.load_error


def test_pricing_url_ssrf_redirects_credentials_and_body_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2-1: Reject credentials, non-https, private/loopback/link-local hosts & redirects, and cap response bodies."""
    import socket

    import httpx

    # 1. Static source_urls validation in load_pricing rejects bad URLs
    bad_urls = [
        "http://example.com/pricing",
        "https://user:pass@example.com/pricing",
        "https://localhost/pricing",
        "https://sub.localhost/pricing",
        "https://127.0.0.1/pricing",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/internal",
        "https://[::1]/pricing",
        "https://[fe80::1]/pricing",
    ]
    for idx, url in enumerate(bad_urls):
        yml = tmp_path / f"ssrf_{idx}.yml"
        yml.write_text(
            f'schema_version: 1\nupdated_at: "2026-12-24"\nsource_urls:\n  bad: "{url}"\n',
            encoding="utf-8",
        )
        cfg = pricing.load_pricing(yml)
        assert cfg.load_error is not None, f"Expected load_error for {url}"

    # 2. DNS-resolved private/loopback/link-local/failed lookups fail closed in _default_http_get
    dns_map: dict[str, list[str] | OSError] = {
        "public.example": ["93.184.216.34"],
        "public2.example": ["93.184.216.35"],
        "rebinding-loopback.example": ["127.0.0.1"],
        "rebinding-private.example": ["10.10.0.5"],
        "rebinding-metadata.example": ["169.254.169.254"],
        "rebinding-v6.example": ["::1"],
        "nxdomain.example": socket.gaierror("Name or service not known"),
    }

    def _fake_getaddrinfo(
        host: str, port: int, *_args: object, **_kwargs: object
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        entry = dns_map.get(host)
        if entry is None:
            raise socket.gaierror(f"unmapped host {host}")
        if isinstance(entry, OSError):
            raise entry
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                0,
                "",
                (ip, int(port)),
            )
            for ip in entry
        ]

    monkeypatch.setattr(pricing.socket, "getaddrinfo", _fake_getaddrinfo)

    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        u = str(request.url)
        if u == "https://public.example/ok":
            return httpx.Response(200, text="<html>pricing ok</html>")
        if u == "https://public.example/redir-good":
            return httpx.Response(302, headers={"Location": "https://public2.example/final"})
        if u == "https://public2.example/final":
            return httpx.Response(200, text="final body")
        if u == "https://public.example/redir-http":
            return httpx.Response(302, headers={"Location": "http://public2.example/downgrade"})
        if u == "https://public.example/redir-loopback":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/admin"})
        if u == "https://public.example/redir-private-dns":
            return httpx.Response(
                302, headers={"Location": "https://rebinding-private.example/secret"}
            )
        if u == "https://public.example/redir-creds":
            return httpx.Response(
                302, headers={"Location": "https://alice:secret@public2.example/pricing"}
            )
        if u.startswith("https://public.example/loop-"):
            n = int(u.rsplit("-", 1)[1])
            return httpx.Response(302, headers={"Location": f"https://public.example/loop-{n + 1}"})
        if u == "https://public.example/huge-header":
            return httpx.Response(
                200,
                headers={"Content-Length": str(pricing.MAX_HTTP_RESPONSE_BYTES + 10)},
                content=b"small",
            )
        if u == "https://public.example/huge-stream":
            chunk = b"x" * (512 * 1024)
            return httpx.Response(200, content=chunk * 5)
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)

    # Initial DNS-private / NXDOMAIN rejected BEFORE any HTTP request is issued
    for blocked in (
        "https://rebinding-loopback.example/a",
        "https://rebinding-private.example/a",
        "https://rebinding-metadata.example/a",
        "https://rebinding-v6.example/a",
        "https://nxdomain.example/a",
    ):
        with pytest.raises(ValueError):
            pricing._default_http_get(blocked, 5.0, transport=transport)
    assert requested_urls == []

    # Valid public HTTPS and valid public HTTPS redirect succeed
    code, body = pricing._default_http_get("https://public.example/ok", 5.0, transport=transport)
    assert code == 200 and body == "<html>pricing ok</html>"

    code_r, body_r = pricing._default_http_get(
        "https://public.example/redir-good", 5.0, transport=transport
    )
    assert code_r == 200 and body_r == "final body"

    # Malicious redirects fail closed BEFORE fetching redirect target
    for redir_start, forbidden_target_fragment in (
        ("https://public.example/redir-http", "downgrade"),
        ("https://public.example/redir-loopback", "127.0.0.1"),
        ("https://public.example/redir-private-dns", "rebinding-private"),
        ("https://public.example/redir-creds", "alice"),
    ):
        requested_urls.clear()
        with pytest.raises(ValueError):
            pricing._default_http_get(redir_start, 5.0, transport=transport)
        assert requested_urls == [redir_start]
        assert not any(forbidden_target_fragment in u for u in requested_urls)

    # Exceeding max redirects (>3 hops) fails closed
    requested_urls.clear()
    with pytest.raises(ValueError, match="max redirects"):
        pricing._default_http_get("https://public.example/loop-0", 5.0, transport=transport)
    assert len(requested_urls) == pricing.MAX_HTTP_REDIRECTS + 1

    # Oversized responses (> 2 MiB) fail closed (Content-Length and streaming body)
    with pytest.raises(ValueError, match="max size"):
        pricing._default_http_get("https://public.example/huge-header", 5.0, transport=transport)
    with pytest.raises(ValueError, match="max size"):
        pricing._default_http_get("https://public.example/huge-stream", 5.0, transport=transport)
