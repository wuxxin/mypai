"""Single source of truth for host-brokered privileged capability profiles & TOCTOU digests.

Imported by both ``mypai.gateway.system_dispatch`` (request validation & approval dispatch)
and ``mypai.desktop.system_ops`` (host-side ephemeral ``sandbox-ctl run --secret`` execution)
so profile definitions, allowed secret keys, and SHA-256 TOCTOU digests can never drift.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

PrivilegedExecutionMode = Literal["ephemeral_run", "hotrun_detached"]


@dataclass(frozen=True, slots=True)
class PrivilegedProfileSpec:
    """Pre-declared host-brokered privileged capability profile (Phase 21 §3.2 / M23).

    Maps an allowlisted profile name to its fixed binary template, allowed host mount
    roots, and immutable KeePassXC secret URIs so callers can NEVER inject arbitrary
    ``kpxc://`` URIs or shell commands.
    """

    name: str
    description: str
    binary: str
    fixed_prefix_args: tuple[str, ...]
    secret_uris: Mapping[str, str]
    allowed_mount_roots: tuple[str, ...]
    max_args: int = 16
    ssh_auth: bool = False
    default_timeout_seconds: float = 120.0
    max_timeout_seconds: float = 600.0
    allow_network: bool = True
    execution_mode: PrivilegedExecutionMode = "ephemeral_run"

    @property
    def secret_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.secret_uris.keys()))


PRIVILEGED_PROFILES: Mapping[str, PrivilegedProfileSpec] = MappingProxyType(
    {
        "git-push": PrivilegedProfileSpec(
            name="git-push",
            description="Push a verified git branch or tag from an allowlisted repository.",
            binary="git",
            fixed_prefix_args=(
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "push",
            ),
            secret_uris=MappingProxyType({"GH_TOKEN": "kpxc://mypai/mypai@github.com"}),
            allowed_mount_roots=("~/git", "~/agent-shared", "~/.local/state/mypai/work"),
            max_args=12,
            ssh_auth=True,
            default_timeout_seconds=120.0,
            max_timeout_seconds=300.0,
            allow_network=True,
        ),
        "gh-pr-merge": PrivilegedProfileSpec(
            name="gh-pr-merge",
            description="Merge a verified GitHub pull request via gh CLI.",
            binary="gh",
            fixed_prefix_args=("pr", "merge"),
            secret_uris=MappingProxyType({"GH_TOKEN": "kpxc://mypai/mypai@github.com"}),
            allowed_mount_roots=("~/git", "~/agent-shared", "~/.local/state/mypai/work"),
            max_args=12,
            ssh_auth=False,
            default_timeout_seconds=120.0,
            max_timeout_seconds=300.0,
            allow_network=True,
        ),
        "web-task": PrivilegedProfileSpec(
            name="web-task",
            description="Run an allowlisted authenticated web task inside an ephemeral worker.",
            binary="mypai-web-task",
            fixed_prefix_args=(),
            secret_uris=MappingProxyType(
                {"WEB_TASK_CREDENTIAL": "kpxc://mypai/mypai@web-task.localhost"}
            ),
            allowed_mount_roots=("~/agent-shared", "~/.local/state/mypai/work"),
            max_args=16,
            ssh_auth=False,
            default_timeout_seconds=180.0,
            max_timeout_seconds=600.0,
            allow_network=True,
        ),
        "hotrun-omp-real-home": PrivilegedProfileSpec(
            name="hotrun-omp-real-home",
            description=(
                "Spawn a one-time 100% local Strata omp session with real-$HOME access "
                "(sandbox-ctl hotrun --all-access) registered on daemon.sock / #/sessions."
            ),
            binary="omp",
            fixed_prefix_args=("--mode=rpc", "--model", "llama.cpp/chat:medium"),
            secret_uris=MappingProxyType({}),
            allowed_mount_roots=("~/agent-shared",),
            max_args=8,
            ssh_auth=False,
            default_timeout_seconds=1800.0,
            max_timeout_seconds=7200.0,
            allow_network=True,
            execution_mode="hotrun_detached",
        ),
    }
)


def get_privileged_profile(profile: str) -> PrivilegedProfileSpec:
    """Look up a pre-declared privileged capability profile or raise ValueError."""
    clean = str(profile or "").strip().lower()
    spec = PRIVILEGED_PROFILES.get(clean)
    if spec is None:
        allowed = ", ".join(sorted(PRIVILEGED_PROFILES))
        raise ValueError(f"Unknown privileged profile '{profile}'; allowed: {allowed}")
    return spec


def compute_privileged_digest(
    profile: str,
    args: Sequence[str],
    secret_keys: Sequence[str] | None = None,
) -> str:
    """Compute canonical SHA-256 TOCTOU digest over ``{profile, args, secret_keys}``."""
    spec = get_privileged_profile(profile)
    keys = (
        list(spec.secret_keys)
        if secret_keys is None
        else sorted({str(k).strip() for k in secret_keys if str(k).strip()})
    )
    payload = {
        "args": [str(a) for a in args],
        "profile": spec.name,
        "secret_keys": keys,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_privileged_digest(
    profile: str,
    args: Sequence[str],
    expected_digest: str,
    secret_keys: Sequence[str] | None = None,
) -> str:
    """Constant-time verify SHA-256 TOCTOU digest over ``{profile, args, secret_keys}``."""
    clean_expected = str(expected_digest or "").strip().lower()
    if not clean_expected or len(clean_expected) != 64:
        raise ValueError("Invalid or missing privileged execution SHA-256 TOCTOU digest")
    actual = compute_privileged_digest(profile, args, secret_keys)
    if not hmac.compare_digest(actual, clean_expected):
        raise ValueError(
            f"Privileged execution TOCTOU digest mismatch (expected {clean_expected[:12]}, "
            f"computed {actual[:12]}); re-approve before executing"
        )
    return actual


__all__ = [
    "PRIVILEGED_PROFILES",
    "PrivilegedExecutionMode",
    "PrivilegedProfileSpec",
    "compute_privileged_digest",
    "get_privileged_profile",
    "verify_privileged_digest",
]
