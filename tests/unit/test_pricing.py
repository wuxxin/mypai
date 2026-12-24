"""Unit tests for SSOT ``config/pricing.yml``, ``mypai.pricing``, and Phase 20 M0 schemas."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from mypai import pricing
from mypai.gateway.schemas import SessionSteerRequest, SlashCommandSpec
from mypai.inference.router import PRICING_REGISTRY

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
CANONICAL_PRICING_YML = REPO_ROOT / "config" / "pricing.yml"


def test_canonical_pricing_yml_loads_and_matches_router_registry_1_to_1() -> None:
    cfg = pricing.load_pricing(CANONICAL_PRICING_YML)
    assert cfg.load_error is None
    assert cfg.schema_version == 1
    assert cfg.updated_at == "2026-12-24"
    assert cfg.stale_after_days == 90
    assert set(cfg.services_map().keys()) == set(PRICING_REGISTRY.keys())

    for service, expected_dict in PRICING_REGISTRY.items():
        actual = pricing.router_pricing_dict(service, config=cfg)
        for field_name, exp_str in expected_dict.items():
            assert float(actual[field_name]) == pytest.approx(float(exp_str)), (
                f"mismatch on {service}.{field_name}: {actual[field_name]} != {exp_str}"
            )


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
