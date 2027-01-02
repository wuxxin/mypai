"""Cryptographically role-bound Gateway token registry, ASGI middleware, and MCP tool surface."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from mypai.gateway.schemas import (
    CLOUD_RESTRICTED_ROLES,
    CLOUD_RESTRICTED_TOKEN_IDS,
    ROLE_TOKEN_IDS,
    GatewayRoleTokenId,
    GatewayTokenRole,
    RoleTokenRecord,
)

log = logging.getLogger(__name__)

# Canonical Gateway token seeding environment variables (caller sandboxes receive MYPAI_GATEWAY_TOKEN).
ROLE_TOKEN_ENV_VARS: dict[GatewayRoleTokenId, str] = {
    "token:admin": "MYPAI_TOKEN_ADMIN",
    "token:admin-cloud": "MYPAI_TOKEN_ADMIN_CLOUD",
    "token:coordinator": "MYPAI_TOKEN_COORDINATOR",
    "token:peer": "MYPAI_TOKEN_PEER",
    "token:peer-cloud": "MYPAI_TOKEN_PEER_CLOUD",
    "token:limited": "MYPAI_TOKEN_LIMITED",
    "token:dagu-internal": "MYPAI_TOKEN_DAGU_INTERNAL",
    "token:desktop-bridge": "MYPAI_TOKEN_DESKTOP_BRIDGE",
}

ROLE_TO_TOKEN_ID: dict[GatewayTokenRole, GatewayRoleTokenId] = {
    "admin": "token:admin",
    "admin-cloud": "token:admin-cloud",
    "coordinator": "token:coordinator",
    "peer": "token:peer",
    "peer-cloud": "token:peer-cloud",
    "limited": "token:limited",
    "dagu-internal": "token:dagu-internal",
    "desktop-bridge": "token:desktop-bridge",
}

TOKEN_ID_TO_ROLE: dict[GatewayRoleTokenId, GatewayTokenRole] = {
    token_id: role for role, token_id in ROLE_TO_TOKEN_ID.items()
}

DEFAULT_TOKEN_ASSIGNMENTS: dict[GatewayRoleTokenId, str] = {
    "token:admin": "admin local-lifeos, host CLI",
    "token:admin-cloud": "antigravity-gui (cloud-restricted admin)",
    "token:coordinator": "session:principal-chat",
    "token:peer": "session:lifeos-ops, local workers",
    "token:peer-cloud": "session:agy-ops, cloud Dagu workers",
    "token:limited": "AGY_EPHEMERAL=1, omp-call --ephemeral",
    "token:dagu-internal": "mypai-dagu, mypai-dagu-local, mypai-dagu-cron",
    "token:desktop-bridge": "host mypai-desktop-bridge",
}

DEFAULT_ROLE_CAPABILITIES: dict[GatewayTokenRole, tuple[str, ...]] = {
    "admin": (
        "principal_io",
        "board",
        "pim",
        "peers_read",
        "peers_manage",
        "peers_signal",
        "workflows_read",
        "workflows_execute",
        "workflows_change",
        "workflows_admin",
        "media",
        "mpris",
        "devices",
        "privileged_run",
        "system_ops",
    ),
    "admin-cloud": (
        "principal_io",
        "board",
        "peers_read",
        "peers_manage",
        "peers_signal",
        "workflows_read",
        "workflows_execute",
        "workflows_change",
        "workflows_admin",
        "media",
        "mpris",
        "devices",
        "privileged_run",
        "system_ops",
    ),
    "coordinator": (
        "principal_io",
        "board",
        "pim",
        "peers_read",
        "peers_manage",
        "workflows_read",
        "workflows_execute",
        "workflows_change",
        "media",
        "mpris",
        "devices",
        "privileged_run",
    ),
    "peer": (
        "principal_io",
        "board",
        "pim",
        "peers_read",
        "workflows_read",
        "workflows_execute",
        "media",
        "privileged_run",
    ),
    "peer-cloud": (
        "principal_io",
        "board",
        "peers_read",
        "workflows_read",
        "workflows_execute",
        "media",
        "privileged_run",
    ),
    "limited": (
        "principal_io_minimal",
        "media",
    ),
    "dagu-internal": (
        "internal_board",
        "internal_hitl",
        "privileged_run_internal",
        "principal_io",
        "board",
        "pim",
        "media",
    ),
    "desktop-bridge": (
        "bridge_callbacks",
        "ui_tickets",
        "principal_verified",
        "presence",
        "devices",
        "principal_io",
        "board_principal",
        "chat_principal",
        "internal_callbacks",
    ),
}

# Cryptographic local-vs-cloud token classification (fail-closed: cannot be downgraded by headers).
CLOUD_CAPABLE_TOKEN_IDS: frozenset[GatewayRoleTokenId] = CLOUD_RESTRICTED_TOKEN_IDS
LOCAL_ONLY_TOKEN_IDS: frozenset[GatewayRoleTokenId] = frozenset(
    {
        "token:admin",
        "token:coordinator",
        "token:peer",
        "token:dagu-internal",
        "token:desktop-bridge",
    }
)
LOCAL_ONLY_ROLES: frozenset[GatewayTokenRole] = frozenset(
    {
        "admin",
        "coordinator",
        "peer",
        "dagu-internal",
        "desktop-bridge",
    }
)


@dataclass(frozen=True, slots=True)
class RoutePolicyRule:
    """Declarative middleware route access-control rule evaluated fail-closed before handlers."""

    name: str
    pattern: re.Pattern[str]
    methods: frozenset[str] | None = None
    allowed_roles: frozenset[GatewayTokenRole] | None = None
    denied_roles: frozenset[GatewayTokenRole] = frozenset()
    require_principal_verified: bool = False
    deny_cloud_restricted: bool = False
    error: str = "Forbidden for caller role token"

    def matches(self, *, method: str, path: str) -> bool:
        if self.methods is not None and method not in self.methods:
            return False
        return bool(self.pattern.match(path))

    def authorize(self, identity: CallerIdentity) -> tuple[bool, str]:
        if self.deny_cloud_restricted and identity.cloud_restricted:
            return False, self.error
        if identity.role in self.denied_roles:
            return False, self.error
        if self.allowed_roles is not None and identity.role not in self.allowed_roles:
            return False, self.error
        if self.require_principal_verified and not identity.principal_verified:
            return False, self.error
        return True, ""


# Central declarative Route Policy Table enforced by RoleBearerAuthMiddleware (fail-closed).
ROUTE_POLICIES: tuple[RoutePolicyRule, ...] = (
    RoutePolicyRule(
        name="bridge_approval_resolve",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/approvals/[^/]+/resolve$"),
        allowed_roles=frozenset({"desktop-bridge"}),
        require_principal_verified=True,
        error="Bridge callback route requires verified token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="bridge_ask_answer",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/asks/[^/]+/answer$"),
        allowed_roles=frozenset({"desktop-bridge"}),
        require_principal_verified=True,
        error="Bridge callback route requires verified token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="bridge_presence_desktop",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/presence/desktop$"),
        allowed_roles=frozenset({"desktop-bridge"}),
        require_principal_verified=True,
        error="Bridge callback route requires verified token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="bridge_presence_mobile",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/presence/mobile$"),
        allowed_roles=frozenset({"desktop-bridge"}),
        require_principal_verified=True,
        error="Bridge callback route requires verified token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="bridge_desktop_dismissed",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/desktop/dismissed$"),
        allowed_roles=frozenset({"desktop-bridge"}),
        require_principal_verified=True,
        error="Bridge callback route requires verified token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="bridge_ui_tickets",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/ui/tickets$"),
        allowed_roles=frozenset({"desktop-bridge"}),
        require_principal_verified=True,
        error="Bridge callback route requires verified token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="pim_local_only",
        pattern=re.compile(r"^/v1/pim(?:/.*)?$"),
        allowed_roles=LOCAL_ONLY_ROLES,
        deny_cloud_restricted=True,
        error="Route /v1/pim/* is strictly local-only and denied for cloud-restricted tokens",
    ),
    RoutePolicyRule(
        name="chat_local_only",
        pattern=re.compile(r"^/v1/chat/(?:turns|stream|starters)$"),
        allowed_roles=LOCAL_ONLY_ROLES,
        deny_cloud_restricted=True,
        error="Route /v1/chat/* is strictly local-only and denied for cloud-restricted tokens",
    ),
    RoutePolicyRule(
        name="voice_notes_local_only",
        pattern=re.compile(r"^/v1/voice-notes$"),
        allowed_roles=LOCAL_ONLY_ROLES,
        deny_cloud_restricted=True,
        error="Route /v1/voice-notes is strictly local-only and denied for cloud-restricted tokens",
    ),
    RoutePolicyRule(
        name="overview_deny_limited",
        methods=frozenset({"GET"}),
        pattern=re.compile(r"^/v1/overview$"),
        denied_roles=frozenset({"limited"}),
        error="Route GET /v1/overview is denied for token:limited",
    ),
    RoutePolicyRule(
        name="system_admin_only",
        pattern=re.compile(r"^/v1/system(?:/.*)?$"),
        allowed_roles=frozenset({"admin", "admin-cloud"}),
        error="Route /v1/system/* requires token:admin or token:admin-cloud",
    ),
    RoutePolicyRule(
        name="internal_dagu_or_bridge",
        pattern=re.compile(r"^/internal(?:/.*)?$"),
        allowed_roles=frozenset({"dagu-internal", "desktop-bridge"}),
        error="Route /internal/* requires token:dagu-internal or token:desktop-bridge",
    ),
    RoutePolicyRule(
        name="device_action",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/devices/[^/]+/action$"),
        allowed_roles=frozenset({"admin", "admin-cloud", "coordinator", "desktop-bridge"}),
        error="Device action route requires admin or coordinator role token",
    ),
    RoutePolicyRule(
        name="session_manage",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/sessions/[^/]+/(?:start|stop|abort)$"),
        allowed_roles=frozenset({"admin", "coordinator"}),
        deny_cloud_restricted=True,
        error="Session lifecycle route requires local admin or coordinator role token",
    ),
    RoutePolicyRule(
        name="presence_mutate",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/presence/(?:dnd|routing)$"),
        allowed_roles=frozenset({"admin", "coordinator", "desktop-bridge"}),
        deny_cloud_restricted=True,
        error="Presence control route requires local admin, coordinator, or desktop-bridge role token",
    ),
    RoutePolicyRule(
        name="biofeedback_local_only",
        methods=frozenset({"POST"}),
        pattern=re.compile(r"^/v1/biofeedback/(?:checkin|log)$"),
        allowed_roles=frozenset({"admin", "coordinator", "desktop-bridge"}),
        deny_cloud_restricted=True,
        error="Bio-Feedback mutation requires local admin, coordinator, or desktop-bridge role token",
    ),
    RoutePolicyRule(
        name="workflows_deny_limited",
        pattern=re.compile(r"^/v1/workflows(?:/.*)?$"),
        denied_roles=frozenset({"limited"}),
        error="Workflow routes are denied for token:limited",
    ),
    RoutePolicyRule(
        name="privileged_run",
        pattern=re.compile(r"^/v1/privileged/run$"),
        allowed_roles=frozenset(
            {"admin", "admin-cloud", "coordinator", "peer", "peer-cloud", "dagu-internal"}
        ),
        error="Privileged run route is denied for this role token",
    ),
)

_LIMITED_ALLOWED_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", re.compile(r"^/v1/mcp/capabilities$")),
    ("POST", re.compile(r"^/v1/informs$")),
    ("GET", re.compile(r"^/v1/informs(?:/[^/]+)?$")),
    ("POST", re.compile(r"^/v1/asks$")),
    ("GET", re.compile(r"^/v1/asks(?:/[^/]+)?$")),
    ("GET", re.compile(r"^/v1/media/models$")),
    ("POST", re.compile(r"^/v1/media/(?:stt|tts|embedding|image|extract-document)$")),
    ("GET", re.compile(r"^/v1/attachments/[^/]+$")),
    ("POST", re.compile(r"^/v1/attachments$")),
    ("POST", re.compile(r"^/v1/telemetry/turns$")),
)

# Canonical unified mypai MCP tool groups.
_MCP_PRINCIPAL_IO_MINIMAL: tuple[str, ...] = (
    "principal_inform",
    "principal_ask_question",
    "principal_gateway_health",
)
_MCP_PRINCIPAL_IO_EXTENDED: tuple[str, ...] = (
    "principal_request_approval",
    "principal_list_approvals",
    "principal_react",
)
_MCP_MEDIA_TOOLS: tuple[str, ...] = (
    "list_media_models",
    "transcribe_audio",
    "speak_text",
    "embed_text",
    "generate_image",
    "extract_document",
)
_MCP_BOARD_TOOLS: tuple[str, ...] = (
    "board_list",
    "board_get",
    "board_create",
    "board_update",
    "board_action",
    "board_merge",
    "board_plan",
)
_MCP_PEERS_READ_TOOLS: tuple[str, ...] = (
    "peers_policy",
    "list_peers",
    "send_peer",
    "read_inbox",
)
_MCP_PEERS_MANAGE_TOOLS: tuple[str, ...] = (
    "start_peer",
    "abort_peer",
    "stop_peer",
)
_MCP_WORKFLOW_READ_EXEC_TOOLS: tuple[str, ...] = (
    "dagu_read",
    "dagu_watch",
    "dagu_execute",
)
_MCP_WORKFLOW_CHANGE_TOOLS: tuple[str, ...] = ("dagu_change",)
_MCP_MPRIS_AUDIO_TOOLS: tuple[str, ...] = (
    "desktop_play_sound",
    "desktop_mpris",
    "desktop_banner",
)
_MCP_PIM_TOOLS: tuple[str, ...] = (
    "pim_summary",
    "pim_sync",
    "pim_mail_list",
    "pim_mail_read",
    "pim_mail_draft",
    "pim_mail_move",
    "pim_mail_flag",
    "pim_cal_list",
    "pim_cal_upsert",
    "pim_contacts_list",
    "pim_contacts_upsert",
)
_MCP_PRIVILEGED_RUN_TOOLS: tuple[str, ...] = ("privileged_run",)
_MCP_SYSTEM_OPS_TOOLS: tuple[str, ...] = (
    "gateway_system_upgrade",
    "gateway_system_restart",
)

ALL_MCP_TOOLS: tuple[str, ...] = (
    *_MCP_PRINCIPAL_IO_MINIMAL,
    *_MCP_PRINCIPAL_IO_EXTENDED,
    *_MCP_MEDIA_TOOLS,
    *_MCP_BOARD_TOOLS,
    *_MCP_PIM_TOOLS,
    *_MCP_PEERS_READ_TOOLS,
    *_MCP_PEERS_MANAGE_TOOLS,
    *_MCP_WORKFLOW_READ_EXEC_TOOLS,
    *_MCP_WORKFLOW_CHANGE_TOOLS,
    *_MCP_MPRIS_AUDIO_TOOLS,
    *_MCP_PRIVILEGED_RUN_TOOLS,
    *_MCP_SYSTEM_OPS_TOOLS,
)


def hash_role_token(raw_token: str) -> str:
    """Return lowercase SHA-256 hex digest of a raw Bearer token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _normalize_token_id(role_or_token_id: str) -> tuple[GatewayRoleTokenId, GatewayTokenRole]:
    cleaned = role_or_token_id.strip().lower()
    if cleaned in TOKEN_ID_TO_ROLE:
        return cleaned, TOKEN_ID_TO_ROLE[cleaned]
    if cleaned in ROLE_TO_TOKEN_ID:
        return ROLE_TO_TOKEN_ID[cleaned], cleaned
    raise ValueError(
        f"Unknown role or token_id {role_or_token_id!r}; expected one of {ROLE_TOKEN_IDS}"
    )


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """Verified caller identity derived strictly from constant-time role token lookup."""

    token_id: GatewayRoleTokenId
    role: GatewayTokenRole
    principal_verified: bool
    cloud_restricted: bool = False
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.token_id != f"token:{self.role}":
            raise ValueError(f"token_id {self.token_id!r} does not match role {self.role!r}")
        expected_verified = self.token_id == "token:desktop-bridge"
        if self.principal_verified != expected_verified:
            raise ValueError(
                "principal_verified must be True strictly for token:desktop-bridge and False otherwise"
            )
        expected_cloud = self.token_id in CLOUD_RESTRICTED_TOKEN_IDS
        if self.cloud_restricted != expected_cloud:
            raise ValueError(
                "cloud_restricted must be True strictly for cloud-scoped tokens "
                "(token:admin-cloud, token:peer-cloud, token:limited) and False otherwise"
            )

    def has_capability(self, capability: str) -> bool:
        return capability in self.capabilities


@dataclass(slots=True)
class RoleTokenEntry:
    """In-memory hashed role-bound token record (never stores plaintext)."""

    token_id: GatewayRoleTokenId
    role: GatewayTokenRole
    token_sha256: str
    principal_verified: bool
    capabilities: tuple[str, ...]
    cloud_restricted: bool = False
    assigned_to: str = ""
    revoked: bool = False

    def to_identity(self) -> CallerIdentity:
        return CallerIdentity(
            token_id=self.token_id,
            role=self.role,
            principal_verified=self.principal_verified,
            cloud_restricted=self.cloud_restricted,
            capabilities=self.capabilities,
        )

    def to_record(self) -> RoleTokenRecord:
        return RoleTokenRecord(
            token_id=self.token_id,
            role=self.role,
            token_sha256=self.token_sha256,
            principal_verified=self.principal_verified,
            cloud_restricted=self.cloud_restricted,
            capabilities=list(self.capabilities),
            assigned_to=self.assigned_to,
        )


def _identity_from_db_row(row: Mapping[str, Any]) -> CallerIdentity | None:
    """Validate a DB row from principal_role_tokens and enforce bridge & cloud_restricted invariants."""
    if row.get("revoked_at") is not None:
        return None
    raw_tid = str(row.get("token_id") or "").strip().lower()
    raw_role = str(row.get("role") or "").strip().lower()
    if raw_tid not in TOKEN_ID_TO_ROLE or raw_role not in ROLE_TO_TOKEN_ID:
        log.warning("Ignoring invalid role token DB row: token_id=%r role=%r", raw_tid, raw_role)
        return None
    token_id = raw_tid
    role = raw_role
    if token_id != f"token:{role}":
        log.warning("Mismatched role token DB row: token_id=%r role=%r", token_id, role)
        return None
    expected_verified = token_id == "token:desktop-bridge"
    row_verified = bool(row.get("principal_verified", False))
    if row_verified != expected_verified:
        log.warning(
            "Rejecting role token DB row with violated principal_verified invariant: %s",
            token_id,
        )
        return None
    expected_cloud = token_id in CLOUD_RESTRICTED_TOKEN_IDS
    if "cloud_restricted" in row and bool(row.get("cloud_restricted")) != expected_cloud:
        log.warning(
            "Rejecting role token DB row with violated cloud_restricted invariant: %s",
            token_id,
        )
        return None
    raw_caps = row.get("capabilities")
    if isinstance(raw_caps, Sequence) and not isinstance(raw_caps, (str, bytes)):
        caps = tuple(str(c) for c in raw_caps if str(c).strip())
    else:
        caps = DEFAULT_ROLE_CAPABILITIES[role]
    if not caps:
        caps = DEFAULT_ROLE_CAPABILITIES[role]
    return CallerIdentity(
        token_id=token_id,
        role=role,
        principal_verified=expected_verified,
        cloud_restricted=expected_cloud,
        capabilities=caps,
    )


class RoleTokenRegistry:
    """Constant-time SHA-256 registry for the 8 cryptographically role-bound Gateway tokens.

    Seeds from MYPAI_TOKEN_* environment variables (or explicit tokens/hashes) and optionally
    syncs/reads against GatewayDatabase's ``principal_role_tokens`` table.
    """

    def __init__(self, *, db: Any = None) -> None:
        self._db = db
        self._entries: dict[GatewayRoleTokenId, RoleTokenEntry] = {}
        self._synced_to_db = False

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        db: Any = None,
    ) -> RoleTokenRegistry:
        """Seed all configured MYPAI_TOKEN_* role-bound tokens from environment."""
        source = os.environ if env is None else env
        registry = cls(db=db)
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items():
            raw = (source.get(env_var) or "").strip()
            if raw:
                registry.seed_token(token_id, raw)
        return registry

    @property
    def has_tokens(self) -> bool:
        return any(not entry.revoked for entry in self._entries.values())

    @property
    def configured_token_ids(self) -> tuple[GatewayRoleTokenId, ...]:
        return tuple(
            tid for tid in ROLE_TOKEN_IDS if tid in self._entries and not self._entries[tid].revoked
        )

    def get_entry(self, role_or_token_id: str) -> RoleTokenEntry | None:
        token_id, _ = _normalize_token_id(role_or_token_id)
        return self._entries.get(token_id)

    def seed_token(
        self,
        role_or_token_id: str,
        raw_token: str,
        *,
        capabilities: Sequence[str] | None = None,
        assigned_to: str | None = None,
    ) -> RoleTokenEntry:
        """Hash and register one role-bound token (rejects empty or duplicate digests)."""
        clean = raw_token.strip()
        if not clean:
            raise ValueError(f"Empty token value for {role_or_token_id!r}")
        return self.seed_hash(
            role_or_token_id,
            hash_role_token(clean),
            capabilities=capabilities,
            assigned_to=assigned_to,
        )

    def seed_hash(
        self,
        role_or_token_id: str,
        token_sha256: str,
        *,
        capabilities: Sequence[str] | None = None,
        assigned_to: str | None = None,
    ) -> RoleTokenEntry:
        """Register a pre-hashed SHA-256 digest for one of the 6 role-bound token identities."""
        token_id, role = _normalize_token_id(role_or_token_id)
        digest = token_sha256.strip().lower()
        if len(digest) != 64 or not all(ch in "0123456789abcdef" for ch in digest):
            raise ValueError("token_sha256 must be a 64-character lowercase hex SHA-256 digest")
        for existing_id, existing in self._entries.items():
            if existing_id != token_id and not existing.revoked:
                if hmac.compare_digest(existing.token_sha256, digest):
                    raise ValueError(
                        f"Duplicate token secret rejected: {token_id} collides with {existing_id}"
                    )
        eff_caps = (
            tuple(str(c) for c in capabilities if str(c).strip())
            if capabilities is not None
            else DEFAULT_ROLE_CAPABILITIES[role]
        )
        eff_assigned = (
            assigned_to if assigned_to is not None else DEFAULT_TOKEN_ASSIGNMENTS[token_id]
        )
        entry = RoleTokenEntry(
            token_id=token_id,
            role=role,
            token_sha256=digest,
            principal_verified=(token_id == "token:desktop-bridge"),
            cloud_restricted=(token_id in CLOUD_RESTRICTED_TOKEN_IDS),
            capabilities=eff_caps,
            assigned_to=eff_assigned,
            revoked=False,
        )
        # Validate against Pydantic schema invariants.
        entry.to_record()
        self._entries[token_id] = entry
        return entry

    def revoke(self, role_or_token_id: str) -> bool:
        """Mark a token revoked in memory."""
        token_id, _ = _normalize_token_id(role_or_token_id)
        entry = self._entries.get(token_id)
        if entry is None or entry.revoked:
            return False
        entry.revoked = True
        return True

    async def sync_to_db(self, db: Any = None) -> int:
        """Upsert all active seeded token hashes into ``principal_role_tokens``."""
        target_db = db if db is not None else self._db
        if target_db is None or not callable(getattr(target_db, "upsert_role_token", None)):
            return 0
        count = 0
        for entry in self._entries.values():
            if entry.revoked:
                continue
            await target_db.upsert_role_token(
                token_id=entry.token_id,
                role=entry.role,
                token_sha256=entry.token_sha256,
                principal_verified=entry.principal_verified,
                cloud_restricted=entry.cloud_restricted,
                capabilities=list(entry.capabilities),
                assigned_to=entry.assigned_to,
            )
            count += 1
        self._db = target_db
        self._synced_to_db = True
        return count

    def verify_token(self, raw_token: str) -> CallerIdentity | None:
        """Constant-time SHA-256 verification against in-memory seeded tokens."""
        clean = raw_token.strip()
        if not clean or not self._entries:
            return None
        supplied_hash = hash_role_token(clean)
        matched_entry: RoleTokenEntry | None = None
        # Always iterate every registered entry to avoid early-exit timing leaks.
        for entry in self._entries.values():
            is_match = hmac.compare_digest(supplied_hash, entry.token_sha256)
            if is_match and not entry.revoked and matched_entry is None:
                matched_entry = entry
        return matched_entry.to_identity() if matched_entry is not None else None

    async def verify_token_async(
        self,
        raw_token: str,
        *,
        db: Any = None,
    ) -> CallerIdentity | None:
        """Verify token against DB (when synced or present) and/or in-memory registry."""
        clean = raw_token.strip()
        if not clean:
            return None
        supplied_hash = hash_role_token(clean)
        target_db = db if db is not None else self._db
        lookup_fn = getattr(target_db, "lookup_role_token_by_hash", None)

        if self._synced_to_db and callable(lookup_fn):
            row = await lookup_fn(supplied_hash)
            if not isinstance(row, Mapping):
                return None
            stored_hash = str(row.get("token_sha256") or "").strip().lower()
            if not hmac.compare_digest(supplied_hash, stored_hash):
                return None
            identity = _identity_from_db_row(row)
            if identity is not None:
                touch_fn = getattr(target_db, "touch_role_token_used", None)
                if callable(touch_fn):
                    try:
                        await touch_fn(identity.token_id)
                    except Exception:
                        log.debug("Could not touch role token last_used_at", exc_info=True)
            return identity

        identity = self.verify_token(clean)
        if identity is not None:
            return identity

        if callable(lookup_fn):
            row = await lookup_fn(supplied_hash)
            if not isinstance(row, Mapping):
                return None
            stored_hash = str(row.get("token_sha256") or "").strip().lower()
            if not hmac.compare_digest(supplied_hash, stored_hash):
                return None
            return _identity_from_db_row(row)
        return None


def is_cloud_capable_identity(
    identity: CallerIdentity | None = None,
    *,
    role: str | None = None,
    token_id: str | None = None,
) -> bool:
    """Return True if a caller token is cloud-restricted (fail-closed)."""
    if identity is not None:
        return bool(identity.cloud_restricted) or (identity.token_id not in LOCAL_ONLY_TOKEN_IDS)
    clean_tid = (token_id or "").strip().lower()
    if clean_tid:
        return clean_tid not in LOCAL_ONLY_TOKEN_IDS
    clean_role = (role or "").strip().lower()
    if clean_role:
        return clean_role not in LOCAL_ONLY_ROLES
    return True


def is_cloud_restricted(request: Request) -> bool:
    """Return True when the verified request caller is cloud-restricted (fail-closed)."""
    state_flag = getattr(request.state, "cloud_restricted", None)
    if isinstance(state_flag, bool):
        return state_flag
    identity = getattr(request.state, "caller_identity", None)
    if isinstance(identity, CallerIdentity):
        return identity.cloud_restricted
    token_id = getattr(request.state, "token_id", None)
    caller_role = getattr(request.state, "caller_role", None)
    return is_cloud_capable_identity(
        None,
        role=caller_role if isinstance(caller_role, str) else None,
        token_id=token_id if isinstance(token_id, str) else None,
    )


def is_reserved_principal_sender(sender: str | None) -> bool:
    """Return True when a sender identifier claims the reserved ``principal:`` identity."""
    if not isinstance(sender, str):
        return False
    norm = sender.strip().lower()
    return norm == "principal" or norm.startswith("principal:")


def _is_ui_cookie_or_public_path(path: str) -> bool:
    return (
        path == "/health"
        or path == "/ui"
        or path.startswith("/ui/")
        or path == "/dagu"
        or path.startswith("/dagu/")
        or path == "/pulse"
        or path.startswith("/pulse/")
    )


def _check_route_authorization(
    *,
    method: str,
    path: str,
    identity: CallerIdentity,
) -> tuple[bool, str]:
    """Enforce declarative ROUTE_POLICIES strictly from verified CallerIdentity (fail-closed)."""
    effective_method = "GET" if method.upper() == "HEAD" else method.upper()

    for rule in ROUTE_POLICIES:
        if rule.matches(method=effective_method, path=path):
            allowed, reason = rule.authorize(identity)
            if not allowed:
                return False, reason

    # token:limited is strictly restricted to minimal inform/ask/media/capabilities endpoints.
    if identity.role == "limited":
        if any(effective_method == m and pat.match(path) for m, pat in _LIMITED_ALLOWED_RULES):
            return True, ""
        return False, "Route is not permitted for token:limited"

    return True, ""


class RoleBearerAuthMiddleware(BaseHTTPMiddleware):
    """ASGI auth middleware enforcing the 8 cryptographically role-bound Gateway tokens.

    Derives ``request.state.{caller_role, token_id, principal_verified, cloud_restricted,
    caller_capabilities, caller_identity}`` strictly from constant-time SHA-256 verification
    against ``RoleTokenRegistry`` (zero client role header trust).
    """

    def __init__(
        self,
        app: Any,
        *,
        registry: RoleTokenRegistry | None = None,
        db: Any = None,
    ) -> None:
        super().__init__(app)
        self._db = db
        self._registry = registry if registry is not None else RoleTokenRegistry.from_env(db=db)

    @property
    def registry(self) -> RoleTokenRegistry:
        return self._registry

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        request.state.caller_identity = None
        request.state.caller_role = None
        request.state.token_id = None
        request.state.principal_verified = False
        request.state.cloud_restricted = True
        request.state.caller_capabilities = ()
        request.state.is_cloud_caller = True

        path = request.url.path
        if _is_ui_cookie_or_public_path(path):
            return await call_next(request)

        has_db_lookup = callable(getattr(self._db, "lookup_role_token_by_hash", None))
        if not self._registry.has_tokens and not has_db_lookup:
            return JSONResponse(
                {"error": "Gateway role tokens are not configured (fail closed)"},
                status_code=503,
            )

        auth = request.headers.get("authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)
        supplied = auth[len(prefix) :].strip()
        if not supplied:
            return JSONResponse({"error": "Missing Bearer token"}, status_code=401)

        identity = await self._registry.verify_token_async(supplied, db=self._db)
        if identity is None:
            return JSONResponse({"error": "Invalid Bearer token"}, status_code=403)

        allowed, reason = _check_route_authorization(
            method=request.method,
            path=path,
            identity=identity,
        )
        if not allowed:
            return JSONResponse({"error": reason}, status_code=403)

        request.state.caller_identity = identity
        request.state.caller_role = identity.role
        request.state.token_id = identity.token_id
        request.state.principal_verified = identity.principal_verified
        request.state.cloud_restricted = identity.cloud_restricted
        request.state.caller_capabilities = identity.capabilities
        request.state.is_cloud_caller = is_cloud_capable_identity(identity)
        return await call_next(request)


def compute_mcp_tool_surface(role: str | None, *, ephemeral: bool = False) -> dict[str, Any]:
    """Compute server-side role-gated tool surface for unified ``bin/mypai-mcp``.

    Role policy (fail-closed):
    - Unknown/missing role, ``limited``, or ``ephemeral=True``: minimal inform/ask/health + media only;
      zero PIM, workflow, board, peer, desktop, privileged, or system tools.
    - ``peer``: principal-io, board, local PIM, media, read/send peers, workflows (read/watch/execute),
      priv-run; no peer start/abort/stop, no workflow change, no MPRIS/sound, no system ops.
    - ``peer-cloud``: same as ``peer`` EXCEPT zero ``pim_*`` tools (``cloud_restricted=True``).
    - ``coordinator``: peer + local PIM + peer manage (start/abort/stop), workflow change, MPRIS/sound;
      no ``gateway_system_*``.
    - ``admin``: full surface including local ``pim_*`` and ``gateway_system_{upgrade,restart}``.
    - ``admin-cloud``: same as ``admin`` EXCEPT zero ``pim_*`` tools (``cloud_restricted=True``).
    """
    raw_role = str(role or "").strip().lower()
    norm_role: str = raw_role if raw_role in ROLE_TO_TOKEN_ID else "limited"
    is_ephemeral = bool(ephemeral)
    eff_role = "limited" if is_ephemeral else norm_role
    cloud_restricted = eff_role in CLOUD_RESTRICTED_ROLES

    principal_io: list[str] = list(_MCP_PRINCIPAL_IO_MINIMAL)
    media: list[str] = list(_MCP_MEDIA_TOOLS)
    board: list[str] = []
    pim: list[str] = []
    peers: list[str] = []
    workflows: list[str] = []
    desktop: list[str] = []
    privileged: list[str] = []
    system: list[str] = []

    if eff_role == "dagu-internal":
        principal_io.extend(_MCP_PRINCIPAL_IO_EXTENDED)
        board.extend(_MCP_BOARD_TOOLS)
        pim.extend(_MCP_PIM_TOOLS)
        privileged.extend(_MCP_PRIVILEGED_RUN_TOOLS)
    elif eff_role in ("peer", "peer-cloud"):
        principal_io.extend(_MCP_PRINCIPAL_IO_EXTENDED)
        board.extend(_MCP_BOARD_TOOLS)
        if not cloud_restricted:
            pim.extend(_MCP_PIM_TOOLS)
        peers.extend(_MCP_PEERS_READ_TOOLS)
        workflows.extend(_MCP_WORKFLOW_READ_EXEC_TOOLS)
        privileged.extend(_MCP_PRIVILEGED_RUN_TOOLS)
    elif eff_role == "coordinator":
        principal_io.extend(_MCP_PRINCIPAL_IO_EXTENDED)
        board.extend(_MCP_BOARD_TOOLS)
        pim.extend(_MCP_PIM_TOOLS)
        peers.extend([*_MCP_PEERS_READ_TOOLS, *_MCP_PEERS_MANAGE_TOOLS])
        workflows.extend([*_MCP_WORKFLOW_READ_EXEC_TOOLS, *_MCP_WORKFLOW_CHANGE_TOOLS])
        desktop.extend(_MCP_MPRIS_AUDIO_TOOLS)
        privileged.extend(_MCP_PRIVILEGED_RUN_TOOLS)
    elif eff_role in ("admin", "admin-cloud"):
        principal_io.extend(_MCP_PRINCIPAL_IO_EXTENDED)
        board.extend(_MCP_BOARD_TOOLS)
        if not cloud_restricted:
            pim.extend(_MCP_PIM_TOOLS)
        peers.extend([*_MCP_PEERS_READ_TOOLS, *_MCP_PEERS_MANAGE_TOOLS])
        workflows.extend([*_MCP_WORKFLOW_READ_EXEC_TOOLS, *_MCP_WORKFLOW_CHANGE_TOOLS])
        desktop.extend(_MCP_MPRIS_AUDIO_TOOLS)
        privileged.extend(_MCP_PRIVILEGED_RUN_TOOLS)
        system.extend(_MCP_SYSTEM_OPS_TOOLS)

    groups: dict[str, list[str]] = {
        "principal_io": sorted(principal_io),
        "board": sorted(board),
        "pim": sorted(pim),
        "peers": sorted(peers),
        "workflows": sorted(workflows),
        "media": sorted(media),
        "desktop": sorted(desktop),
        "privileged": sorted(privileged),
        "system": sorted(system),
    }

    allowed_tools = sorted({name for tool_list in groups.values() for name in tool_list})
    allowed_set = set(allowed_tools)
    denied_tools = [name for name in sorted(ALL_MCP_TOOLS) if name not in allowed_set]

    return {
        "role": norm_role,
        "effective_role": eff_role,
        "ephemeral": is_ephemeral,
        "cloud_restricted": cloud_restricted,
        "tools": allowed_tools,
        "tool_count": len(allowed_tools),
        "groups": groups,
        "categories": groups,
        "denied_tools": denied_tools,
        "can_pim": bool(pim),
        "can_system_ops": eff_role in ("admin", "admin-cloud"),
        "can_manage_peers": eff_role in ("coordinator", "admin", "admin-cloud"),
        "can_mutate_workflows": eff_role in ("coordinator", "admin", "admin-cloud"),
        "can_privileged_run": eff_role
        in ("peer", "peer-cloud", "coordinator", "admin", "admin-cloud", "dagu-internal"),
    }


_PIM_SECRET_ENV_KEYS: tuple[str, ...] = (
    "PIM_IMAP_PASSWORD",
    "PIM_CALDAV_PASSWORD",
    "PIM_CARDDAV_PASSWORD",
)

_GATEWAY_PRIVATE_ENV_KEYS: tuple[str, ...] = (
    *ROLE_TOKEN_ENV_VARS.values(),
    *_PIM_SECRET_ENV_KEYS,
    "SIGNAL_OWNER_UUID",
    "PRINCIPAL_GATEWAY_UI_PASSWORD",
    "DAGU_AUTH_BASIC_USERNAME",
    "DAGU_AUTH_BASIC_PASSWORD",
    "MYPAI_PULSE_TOKEN",
    "PULSE_TOKEN",
)


def sanitize_child_gateway_env(
    base_env: Mapping[str, str] | None = None,
    *,
    role: str | None = None,
) -> dict[str, str]:
    """Build a child subprocess env stripping all Gateway server secrets and injecting one role token.

    Unconditionally strips ``MYPAI_TOKEN_*``, ``PIM_*_PASSWORD``, ``SIGNAL_OWNER_UUID``,
    ``PRINCIPAL_GATEWAY_UI_PASSWORD``, ``DAGU_AUTH_BASIC_*``, and ``MYPAI_PULSE_TOKEN``
    from child agents/sessions (Gateway is the sole PIM credential vault). When *role* is
    provided and the corresponding ``MYPAI_TOKEN_<ROLE>`` is present in *base_env*, sets
    ``MYPAI_GATEWAY_TOKEN`` strictly to that scoped role token.
    """
    source = os.environ if base_env is None else base_env
    child = dict(source)
    norm_role = role.strip().lower() if isinstance(role, str) and role.strip() else ""
    scoped_token = ""
    if norm_role:
        token_id = ROLE_TO_TOKEN_ID.get(norm_role)  # type: ignore[arg-type]
        if token_id is not None:
            env_key = ROLE_TOKEN_ENV_VARS[token_id]
            scoped_token = (source.get(env_key) or "").strip()
    for secret_key in _GATEWAY_PRIVATE_ENV_KEYS:
        child.pop(secret_key, None)
    if scoped_token:
        child["MYPAI_GATEWAY_TOKEN"] = scoped_token
    else:
        child.pop("MYPAI_GATEWAY_TOKEN", None)
    return child


__all__ = [
    "ALL_MCP_TOOLS",
    "CLOUD_CAPABLE_TOKEN_IDS",
    "CLOUD_RESTRICTED_ROLES",
    "CLOUD_RESTRICTED_TOKEN_IDS",
    "DEFAULT_ROLE_CAPABILITIES",
    "DEFAULT_TOKEN_ASSIGNMENTS",
    "LOCAL_ONLY_ROLES",
    "LOCAL_ONLY_TOKEN_IDS",
    "ROLE_TOKEN_ENV_VARS",
    "ROLE_TOKEN_IDS",
    "ROLE_TO_TOKEN_ID",
    "ROUTE_POLICIES",
    "TOKEN_ID_TO_ROLE",
    "CallerIdentity",
    "RoleBearerAuthMiddleware",
    "RoleTokenEntry",
    "RoleTokenRegistry",
    "RoutePolicyRule",
    "compute_mcp_tool_surface",
    "hash_role_token",
    "is_cloud_capable_identity",
    "is_cloud_restricted",
    "is_reserved_principal_sender",
    "sanitize_child_gateway_env",
]
