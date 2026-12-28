"""Atomic system_ops & privileged-run preflight and approval-gated dispatch to mypai-desktop-bridge."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.desktop_client import DesktopBridgeClient

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PrivilegedProfileSpec:
    """Pre-declared host-brokered privileged capability profile (callers never pass kpxc:// URIs)."""

    name: str
    description: str
    secret_keys: tuple[str, ...]
    max_args: int = 16


PRIVILEGED_PROFILES: dict[str, PrivilegedProfileSpec] = {
    "git-push": PrivilegedProfileSpec(
        name="git-push",
        description="Push verified commits to remote using ephemeral host credentials",
        secret_keys=("GH_TOKEN",),
        max_args=12,
    ),
    "gh-pr-merge": PrivilegedProfileSpec(
        name="gh-pr-merge",
        description="Merge an approved GitHub pull request using ephemeral GH_TOKEN",
        secret_keys=("GH_TOKEN",),
        max_args=12,
    ),
    "web-task": PrivilegedProfileSpec(
        name="web-task",
        description="Run an authenticated ephemeral web-automation task",
        secret_keys=("WEB_TASK_CREDENTIAL",),
        max_args=16,
    ),
}

_FORBIDDEN_KPXC_RE = re.compile(r"kpxc://", re.IGNORECASE)
_FORBIDDEN_SHELL_RE = re.compile(r"(?:[;|`]|\$\(|\&\&|\x00|\r|\n)")
_FORBIDDEN_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"secret", "secrets", "secret_keys", "kpxc", "kpxc_uri", "kpxc_uris", "env_secrets"}
)


def compute_privileged_digest(
    *,
    profile: str,
    args: Sequence[str],
    secret_keys: Sequence[str],
) -> str:
    """Compute canonical SHA-256 TOCTOU digest over ``{profile, args, secret_keys}``."""
    canonical = json.dumps(
        {
            "args": [str(a) for a in args],
            "profile": profile.strip(),
            "secret_keys": sorted(str(k) for k in secret_keys),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _contains_kpxc_uri(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_FORBIDDEN_KPXC_RE.search(value))
    if isinstance(value, Mapping):
        return any(_contains_kpxc_uri(str(k)) or _contains_kpxc_uri(v) for k, v in value.items())
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return any(_contains_kpxc_uri(item) for item in value)
    return False


def validate_privileged_run_request(
    *,
    profile: str,
    args: Sequence[str],
    raw_payload: Mapping[str, Any] | None = None,
) -> tuple[PrivilegedProfileSpec, list[str]]:
    """Validate privileged profile and arguments; strictly reject arbitrary kpxc:// URIs."""
    if raw_payload is not None:
        for key in raw_payload:
            if str(key).strip().lower() in _FORBIDDEN_PAYLOAD_KEYS:
                raise ValueError(
                    f"Callers may not supply '{key}' or arbitrary kpxc:// URIs; "
                    "use a pre-declared capability profile."
                )
        if _contains_kpxc_uri(raw_payload):
            raise ValueError(
                "Arbitrary kpxc:// URIs are forbidden in privileged run requests; "
                "use a pre-declared capability profile."
            )

    clean_profile = (profile or "").strip().lower()
    if _contains_kpxc_uri(clean_profile):
        raise ValueError("Arbitrary kpxc:// URIs are forbidden in profile.")
    spec = PRIVILEGED_PROFILES.get(clean_profile)
    if spec is None:
        allowed = ", ".join(sorted(PRIVILEGED_PROFILES))
        raise ValueError(
            f"Unknown privileged capability profile {profile!r}; allowed profiles: {allowed}"
        )

    if isinstance(args, (str, bytes)) or not isinstance(args, Sequence):
        raise ValueError("args must be a list of strings")
    if len(args) > spec.max_args:
        raise ValueError(f"Too many arguments for profile '{spec.name}' (max {spec.max_args})")

    clean_args: list[str] = []
    for raw_arg in args:
        if not isinstance(raw_arg, str):
            raise ValueError("Every entry in args must be a string")
        arg = raw_arg.strip()
        if not arg:
            raise ValueError("Empty argument strings are not allowed")
        if len(arg) > 512:
            raise ValueError("Argument exceeds maximum length (512 chars)")
        if _contains_kpxc_uri(arg):
            raise ValueError("Arbitrary kpxc:// URIs are forbidden in privileged run arguments.")
        if arg == "--secret" or arg.startswith("--secret="):
            raise ValueError("Callers may not pass --secret flags to privileged profiles.")
        if _FORBIDDEN_SHELL_RE.search(arg):
            raise ValueError(f"Disallowed shell metacharacter or control char in arg: {arg!r}")
        clean_args.append(arg)

    return spec, clean_args


async def request_system_op(
    *,
    desktop: DesktopBridgeClient,
    config: GatewayConfig,
    route_approval_fn: Callable[..., Awaitable[dict[str, Any]]],
    action: Literal["restart", "upgrade"],
    target: str | None = None,
    source: str = "signal:/system",
    caller_type: str | None = None,
    llm: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run host preflight on mypai-desktop-bridge and create a mandatory HIGH-RISK approval."""
    status_code, preflight = await desktop.system_preflight(action, target)
    if status_code >= 400 or not preflight.get("ok"):
        return status_code if status_code >= 400 else 400, {
            "ok": False,
            "error": str(preflight.get("error") or "Host preflight failed"),
            "preflight": preflight,
        }

    norm_target = str(preflight.get("target") or target or "mypai")
    summary = str(preflight.get("summary") or f"System {action}: {norm_target}")
    if not preflight.get("valid", True):
        summary = f"⚠️ PREFLIGHT VALIDATION FAILED\n{summary}"

    meta: dict[str, Any] = {
        "system_op": {
            "action": action,
            "target": norm_target,
            "preflight": preflight,
            "preflight_digest": preflight.get("preflight_digest"),
        }
    }
    if caller_type:
        meta["caller_type"] = caller_type
    if llm:
        meta["llm"] = llm

    approval = await route_approval_fn(
        source=source,
        title=f"System {action}: {norm_target}",
        summary=summary,
        risk="high",
        urgency="urgent",
        mode="async",
        ttl_seconds=config.routing.default_approval_ttl_seconds,
        metadata=meta,
    )
    return 202, {
        "ok": True,
        "action": action,
        "target": norm_target,
        "approval": approval,
        "preflight": preflight,
    }


async def request_privileged_run(
    *,
    desktop: DesktopBridgeClient,
    config: GatewayConfig,
    route_approval_fn: Callable[..., Awaitable[dict[str, Any]]],
    profile: str,
    args: Sequence[str],
    source: str = "agent:/privileged",
    caller_role: str = "",
    token_id: str | None = None,
    reason: str | None = None,
    mode: Literal["async", "wait"] = "async",
    caller_type: str | None = None,
    llm: str | None = None,
    raw_payload: Mapping[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Validate profile/args, compute SHA-256 TOCTOU digest, and raise HIGH-RISK cc_both approval."""
    try:
        spec, clean_args = validate_privileged_run_request(
            profile=profile,
            args=args,
            raw_payload=raw_payload,
        )
    except ValueError as exc:
        return 422, {"ok": False, "error": str(exc)}

    secret_keys = list(spec.secret_keys)
    preflight: dict[str, Any] = {
        "ok": True,
        "valid": True,
        "profile": spec.name,
        "description": spec.description,
        "args": clean_args,
        "secret_keys": secret_keys,
    }

    preflight_fn = getattr(desktop, "privileged_preflight", None)
    if callable(preflight_fn):
        pf_raw = await preflight_fn(profile=spec.name, args=clean_args)
        if isinstance(pf_raw, tuple) and len(pf_raw) == 2:
            pf_rc, pf_data = int(pf_raw[0]), pf_raw[1]
        elif isinstance(pf_raw, Mapping):
            pf_data = dict(pf_raw)
            pf_rc = 200 if pf_data.get("ok", True) else int(pf_data.get("status_code") or 400)
        else:
            pf_rc, pf_data = 502, {"ok": False, "error": "Invalid privileged preflight response"}
        if pf_rc >= 400 or not isinstance(pf_data, Mapping) or not pf_data.get("ok"):
            err = (
                str(pf_data.get("error"))
                if isinstance(pf_data, Mapping) and pf_data.get("error")
                else "Host privileged preflight failed"
            )
            return pf_rc if pf_rc >= 400 else 400, {
                "ok": False,
                "error": err,
                "preflight": dict(pf_data) if isinstance(pf_data, Mapping) else {},
            }
        preflight.update(dict(pf_data))
        raw_pf_keys = pf_data.get("secret_keys")
        if isinstance(raw_pf_keys, Sequence) and not isinstance(raw_pf_keys, (str, bytes)):
            secret_keys = [str(k) for k in raw_pf_keys if str(k).strip()]
            preflight["secret_keys"] = secret_keys

    digest = compute_privileged_digest(
        profile=spec.name,
        args=clean_args,
        secret_keys=secret_keys,
    )
    preflight["digest"] = digest

    args_preview = " ".join(clean_args) if clean_args else "(none)"
    summary_lines = [
        f"Profile: {spec.name} ({spec.description})",
        f"Args: {args_preview}",
        f"Secrets (ephemeral in-memory): {', '.join(secret_keys)}",
        f"TOCTOU SHA-256: {digest[:16]}...",
    ]
    if reason and reason.strip():
        summary_lines.append(f"Reason: {reason.strip()[:300]}")
    if caller_role:
        summary_lines.append(f"Caller role: {caller_role}")
    summary = "\n".join(summary_lines)
    preflight.setdefault("summary", summary)

    meta: dict[str, Any] = {
        "privileged_run": {
            "profile": spec.name,
            "args": clean_args,
            "secret_keys": secret_keys,
            "digest": digest,
            "preflight": preflight,
            "caller_role": caller_role,
            "token_id": token_id,
            "reason": reason.strip() if isinstance(reason, str) and reason.strip() else None,
        }
    }
    if caller_type:
        meta["caller_type"] = caller_type
    if llm:
        meta["llm"] = llm

    approval = await route_approval_fn(
        source=source,
        title=f"Privileged run: {spec.name}",
        summary=summary,
        risk="high",
        urgency="urgent",
        mode=mode,
        ttl_seconds=config.routing.default_approval_ttl_seconds,
        action_hash=digest,
        metadata=meta,
    )
    return 202, {
        "ok": True,
        "profile": spec.name,
        "args": clean_args,
        "secret_keys": secret_keys,
        "digest": digest,
        "approval": approval,
        "preflight": preflight,
    }


def _normalize_bridge_result(raw: Any) -> tuple[int, dict[str, Any]]:
    if isinstance(raw, tuple) and len(raw) == 2:
        rc = int(raw[0])
        data = dict(raw[1]) if isinstance(raw[1], Mapping) else {"raw": raw[1]}
        return rc, data
    if isinstance(raw, Mapping):
        data = dict(raw)
        ok = data.get("ok", True)
        if ok:
            return int(data.get("status_code") or 200), data
        return int(data.get("status_code") or 500), data
    return 502, {"ok": False, "error": "Unexpected desktop-bridge response"}


async def dispatch_privileged_run_if_present(
    *,
    desktop: DesktopBridgeClient,
    channel: ChannelAdapter,
    log_event_fn: Callable[..., Awaitable[None]],
    dispatched_ids: set[str],
    approval: dict[str, Any],
) -> None:
    """Idempotently verify TOCTOU digest and dispatch an approved privileged_run via desktop-bridge."""
    raw_meta = approval.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    priv_op = meta.get("privileged_run")
    if not isinstance(priv_op, dict):
        return

    ap_id = str(approval.get("id") or "")
    if ap_id and ap_id in dispatched_ids:
        return
    if ap_id:
        dispatched_ids.add(ap_id)
        if len(dispatched_ids) > 500:
            dispatched_ids.clear()

    profile = str(priv_op.get("profile") or "").strip().lower()
    raw_args = priv_op.get("args")
    args = [str(a) for a in raw_args] if isinstance(raw_args, list) else []
    raw_keys = priv_op.get("secret_keys")
    secret_keys = [str(k) for k in raw_keys] if isinstance(raw_keys, list) else []
    expected_digest = str(priv_op.get("digest") or "").strip().lower()

    try:
        spec, clean_args = validate_privileged_run_request(profile=profile, args=args)
    except ValueError as exc:
        await log_event_fn(
            "privileged_run_failed",
            source=str(approval.get("source") or "privileged-run"),
            channel="desktop-bridge",
            summary=f"[privileged:{profile}] validation failed approval={ap_id}: {exc}",
            payload={"profile": profile, "approval_id": ap_id, "error": str(exc)},
        )
        await channel.send_message(
            f"❌ **Privileged run rejected** · `{profile}` ({exc})",
            text_mode="styled",
        )
        return

    eff_keys = secret_keys or list(spec.secret_keys)
    recomputed = compute_privileged_digest(
        profile=spec.name,
        args=clean_args,
        secret_keys=eff_keys,
    )
    if not expected_digest or recomputed != expected_digest:
        err = "TOCTOU digest mismatch on approved privileged_run"
        await log_event_fn(
            "privileged_run_failed",
            source=str(approval.get("source") or "privileged-run"),
            channel="desktop-bridge",
            summary=f"[privileged:{spec.name}] {err} approval={ap_id}",
            payload={
                "profile": spec.name,
                "approval_id": ap_id,
                "expected_digest": expected_digest,
                "recomputed_digest": recomputed,
            },
        )
        await channel.send_message(
            f"❌ **Privileged run aborted** · `{spec.name}` ({err})",
            text_mode="styled",
        )
        return

    run_fn = getattr(desktop, "run_privileged", None)
    if not callable(run_fn):
        rc, res = 503, {"ok": False, "error": "Desktop bridge run_privileged RPC not available"}
    else:
        raw_res = await run_fn(
            profile=spec.name,
            args=clean_args,
            digest=expected_digest,
            approval_id=ap_id,
        )
        rc, res = _normalize_bridge_result(raw_res)

    ok = rc < 400 and bool(res.get("ok", True))
    await log_event_fn(
        "privileged_run_dispatched" if ok else "privileged_run_failed",
        source=str(approval.get("source") or "privileged-run"),
        channel="desktop-bridge",
        summary=f"[privileged:{spec.name}] approval={ap_id} http={rc}",
        payload={
            "profile": spec.name,
            "args": clean_args,
            "digest": expected_digest,
            "approval_id": ap_id,
            "result": res,
        },
    )
    if not ok:
        err = res.get("error") or f"HTTP {rc}"
        await channel.send_message(
            f"❌ **Privileged run failed** · `{spec.name}` ({err})",
            text_mode="styled",
        )


async def dispatch_system_op_if_present(
    *,
    desktop: DesktopBridgeClient,
    channel: ChannelAdapter,
    log_event_fn: Callable[..., Awaitable[None]],
    dispatched_ids: set[str],
    approval: dict[str, Any],
) -> None:
    """Idempotently execute an approved system_op or privileged_run via mypai-desktop-bridge."""
    raw_meta = approval.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    if isinstance(meta.get("privileged_run"), dict):
        await dispatch_privileged_run_if_present(
            desktop=desktop,
            channel=channel,
            log_event_fn=log_event_fn,
            dispatched_ids=dispatched_ids,
            approval=approval,
        )
    sys_op = meta.get("system_op")
    if not isinstance(sys_op, dict):
        return

    action = str(sys_op.get("action") or "").strip().lower()
    target = str(sys_op.get("target") or "").strip()
    ap_id = str(approval.get("id") or "")
    if ap_id and ap_id in dispatched_ids:
        return
    if ap_id:
        dispatched_ids.add(ap_id)
        if len(dispatched_ids) > 500:
            dispatched_ids.clear()

    if action == "restart":
        rc, res = await desktop.system_restart(target, approval_id=ap_id)
    elif action == "upgrade":
        expected_digest = str(sys_op.get("preflight_digest") or "").strip() or None
        rc, res = await desktop.system_upgrade(
            target,
            approval_id=ap_id,
            expected_digest=expected_digest,
        )
    else:
        log.warning("Ignoring unknown system_op action %r on approval %s", action, ap_id)
        return

    await log_event_fn(
        "system_op_dispatched" if rc < 400 else "system_op_failed",
        source=str(approval.get("source") or "system-ops"),
        channel="desktop-bridge",
        summary=f"[system:{action}:{target}] approval={ap_id} http={rc}",
        payload={"action": action, "target": target, "approval_id": ap_id, "result": res},
    )
    if rc >= 400:
        err = res.get("error") or f"HTTP {rc}"
        await channel.send_message(
            f"❌ **System {action} failed to dispatch** · `{target}` ({err})",
            text_mode="styled",
        )


__all__ = [
    "PRIVILEGED_PROFILES",
    "PrivilegedProfileSpec",
    "compute_privileged_digest",
    "dispatch_privileged_run_if_present",
    "dispatch_system_op_if_present",
    "request_privileged_run",
    "request_system_op",
    "validate_privileged_run_request",
]
