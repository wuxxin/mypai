"""Dagu (:22080) HTTP API v1 client and bidirectional approval callback adapter."""

from __future__ import annotations

import asyncio
import logging
import shlex
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx

from mypai.gateway.config import GatewayConfig
from mypai.gateway.media import StagedAttachment

log = logging.getLogger(__name__)

ACTIVE_STATUS_LABELS = frozenset({"running", "waiting", "queued"})


def parse_dagu_callback_url(url: str) -> tuple[str, str, str] | None:
    """Parse ``dagu://<dag_name>/<dag_run_id>/<step_name>`` into (dag_name, run_id, step_name)."""
    if not url.startswith("dagu://"):
        return None
    parsed = urlparse(url)
    dag_name = unquote(parsed.netloc).strip()
    parts = [unquote(p) for p in parsed.path.split("/") if p]
    if not dag_name or len(parts) != 2:
        return None
    return dag_name, parts[0], parts[1]


def _format_enqueue_params(params: str | dict[str, Any] | None) -> str:
    """Format dict or string DAG parameters for Dagu's v1 enqueue endpoint."""
    if params is None:
        return ""
    if isinstance(params, str):
        return params.strip()
    tokens: list[str] = []
    for key, value in params.items():
        clean_key = str(key).strip()
        if not clean_key or value is None:
            continue
        tokens.append(f"{clean_key}={shlex.quote(str(value))}")
    return " ".join(tokens)


def _extract_queue_counts(item: dict[str, Any]) -> dict[str, int]:
    """Extract running/queued/max_concurrency counts from a Dagu queue object."""
    raw_running = item.get("runningCount")
    if isinstance(raw_running, int):
        running = raw_running
    else:
        running_items = item.get("running")
        running = len(running_items) if isinstance(running_items, list) else 0

    raw_queued = item.get("queuedCount")
    if isinstance(raw_queued, int):
        queued = raw_queued
    else:
        queued_items = item.get("queued")
        queued = len(queued_items) if isinstance(queued_items, list) else 0

    raw_max = item.get("maxConcurrency")
    max_concurrency = int(raw_max) if isinstance(raw_max, int) else 0
    return {
        "running": max(0, running),
        "queued": max(0, queued),
        "total": max(0, running) + max(0, queued),
        "max_concurrency": max(0, max_concurrency),
    }


def _build_params_string(params: str, attachments: list[StagedAttachment] | None) -> str:
    """Combine explicit CLI-style params with any staged Signal attachment paths."""
    tokens: list[str] = []
    if params.strip():
        tokens.append(params.strip())
    if attachments:
        # Expose the primary staged file as INPUT_FILE=... and all files as INPUT_FILES=...
        primary = str(attachments[0].file_path)
        tokens.append(f"INPUT_FILE={shlex.quote(primary)}")
        if len(attachments) > 1:
            joined = ":".join(str(a.file_path) for a in attachments)
            tokens.append(f"INPUT_FILES={shlex.quote(joined)}")
    return " ".join(tokens)


class DaguWorkflowTrigger:
    """Phase 3 WorkflowTrigger backed by Dagu's v1 REST API (:22080)."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = config
        self._base = config.dagu_base_url.rstrip("/")
        auth: httpx.BasicAuth | None = None
        if config.dagu_auth_password:
            auth = httpx.BasicAuth(config.dagu_auth_user, config.dagu_auth_password)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=f"{self._base}/",
            auth=auth,
            timeout=httpx.Timeout(15.0, connect=5.0),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _fetch_dag_queue(self, name: str) -> str:
        try:
            resp = await self._client.get(f"api/v1/dags/{quote(name, safe='')}")
            if resp.status_code == 200:
                detail = resp.json()
                dag_obj = detail.get("dag") if isinstance(detail, dict) else None
                if isinstance(dag_obj, dict) and dag_obj.get("queue"):
                    return str(dag_obj["queue"]).strip()
        except Exception:
            pass
        return "default"

    async def list_dags(
        self,
        *,
        prefix: str | None = None,
        per_page: int = 100,
    ) -> list[dict[str, Any]]:
        """Query Dagu's read-only GET /api/v1/dags endpoint, optionally filtering by name prefix."""
        resp = await self._client.get("api/v1/dags", params={"perPage": per_page})
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        raw_dags = data.get("dags") if isinstance(data, dict) else None
        if not isinstance(raw_dags, list):
            return []
        items = [item for item in raw_dags if isinstance(item, dict)]
        if not prefix:
            return items
        filtered: list[dict[str, Any]] = []
        for item in items:
            raw_dag = item.get("dag")
            dag_meta = raw_dag if isinstance(raw_dag, dict) else {}
            candidate = str(item.get("fileName") or dag_meta.get("name") or "")
            if candidate.startswith(prefix):
                filtered.append(item)
        return filtered

    async def list_workflows(self) -> str:
        """List available Dagu DAG definitions grouped by queue, formatted for Signal styled mode."""
        try:
            resp = await self._client.get("api/v1/dags", params={"perPage": 50})
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError as exc:
            log.warning("Dagu list_workflows failed: %s", exc)
            return f"⚠️ **Dagu unreachable** · {self._base}: {exc}"

        dags = data.get("dags") if isinstance(data, dict) else None
        if not isinstance(dags, list) or not dags:
            return "⚡ **Workflows** · none found"

        parsed: list[dict[str, str]] = []
        missing_queue_idxs: list[int] = []
        for item in dags[:25]:
            if not isinstance(item, dict):
                continue
            file_name = str(item.get("fileName") or "")
            dag_meta = item.get("dag") if isinstance(item.get("dag"), dict) else {}
            name = str(dag_meta.get("name") or file_name)
            desc = str(dag_meta.get("description") or "").strip()
            queue = str(dag_meta.get("queue") or "").strip()
            latest = item.get("latestDAGRun")
            status_str = ""
            if isinstance(latest, dict) and latest.get("statusLabel"):
                status_str = f" [{latest['statusLabel']}]"
            if item.get("suspended"):
                status_str += " (suspended)"
            if not queue:
                missing_queue_idxs.append(len(parsed))
            parsed.append({"name": name, "desc": desc, "queue": queue, "status": status_str})

        if missing_queue_idxs:
            queues = await asyncio.gather(
                *(self._fetch_dag_queue(parsed[i]["name"]) for i in missing_queue_idxs)
            )
            for idx, q in zip(missing_queue_idxs, queues, strict=True):
                parsed[idx]["queue"] = q

        grouped: dict[str, list[dict[str, str]]] = {}
        for entry in parsed:
            grouped.setdefault(entry["queue"] or "default", []).append(entry)

        ordered_queues = sorted(
            grouped.keys(),
            key=lambda q: (0 if q == "local" else 1 if q == "cloud" else 2, q),
        )
        breakdown = ", ".join(f"{len(grouped[q])} {q}" for q in ordered_queues)
        sections = [f"⚡ **Workflows** · {len(parsed)} ({breakdown})"]

        for q in ordered_queues:
            q_lines = [f"**{q}**"]
            for entry in grouped[q]:
                suffix = f" — {entry['desc'][:65]}" if entry["desc"] else ""
                q_lines.append(f"• `{entry['name']}`{entry['status']}{suffix}")
            sections.append("\n".join(q_lines))

        sections.append(f"*Run `/workflow <name>` · {self._base}/*")
        return "\n\n".join(sections)

    async def trigger(
        self,
        name: str,
        params: str = "",
        attachments: list[StagedAttachment] | None = None,
    ) -> str:
        """Enqueue a Dagu workflow run so global queues (e.g. local, cloud) are strictly respected."""
        clean_name = name.strip()
        if not clean_name:
            return await self.list_workflows()

        param_str = _build_params_string(params, attachments)
        body: dict[str, Any] = {}
        if param_str:
            body["params"] = param_str

        encoded = quote(clean_name, safe="")
        try:
            resp = await self._client.post(f"api/v1/dags/{encoded}/enqueue", json=body)
            if resp.status_code == 404:
                return f"⛔ **Not found** · workflow `{clean_name}` (use `/workflow list`)"
            resp.raise_for_status()
            payload = resp.json()
        except httpx.HTTPError as exc:
            log.warning("Dagu trigger '%s' failed: %s", clean_name, exc)
            return f"⚠️ **Trigger failed** · `{clean_name}`: {exc}"

        run_id = str(payload.get("dagRunId") or "unknown")
        short_id = run_id[:8]
        run_url = f"{self._base}/dag-runs/{encoded}/{quote(run_id, safe='')}"
        param_note = f"\n• **Params:** `{param_str}`" if param_str else ""
        return f"⚡ **Started** `{clean_name}` · `{short_id}` ({run_url}){param_note}"

    async def active_runs(self) -> list[dict[str, Any]]:
        """Return currently running, waiting, or queued DAG runs for /status."""
        try:
            resp = await self._client.get("api/v1/dag-runs", params={"limit": 20})
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError as exc:
            log.debug("Dagu active_runs query failed: %s", exc)
            return []

        runs = data.get("dagRuns") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            return []

        active: list[dict[str, Any]] = []
        for item in runs:
            if not isinstance(item, dict):
                continue
            label = str(item.get("statusLabel") or "").lower()
            if label in ACTIVE_STATUS_LABELS:
                active.append(
                    {
                        "name": str(item.get("name") or ""),
                        "dagRunId": str(item.get("dagRunId") or ""),
                        "status": label,
                    }
                )
        return active

    async def resolve_step(
        self,
        dag_name: str,
        dag_run_id: str,
        step_name: str,
        *,
        decision: str,
        note: str | None = None,
    ) -> bool:
        """Resolve a waiting Dagu approval gate from Signal.

        Returns True when Dagu accepted the resolution OR when the step was already
        resolved (e.g. via the Dagu Web UI first — HTTP 400/409). Raises on transient
        errors so ApprovalService's retry loop can retry.
        """
        enc_name = quote(dag_name, safe="")
        enc_run = quote(dag_run_id, safe="")
        enc_step = quote(step_name, safe="")

        if decision == "approved":
            path = f"api/v1/dag-runs/{enc_name}/{enc_run}/steps/{enc_step}/approve"
            body: dict[str, Any] = {"inputs": {"note": note}} if note else {}
        else:
            path = f"api/v1/dag-runs/{enc_name}/{enc_run}/steps/{enc_step}/reject"
            reason = note or f"Resolved via Principal Gateway ({decision})"
            body = {"reason": reason}

        resp = await self._client.post(path, json=body)
        if resp.status_code in (400, 409):
            log.info(
                "Dagu step %s/%s/%s already resolved (HTTP %d); treating callback as idempotent.",
                dag_name,
                dag_run_id,
                step_name,
                resp.status_code,
            )
            return True
        resp.raise_for_status()
        return True

    async def enqueue_dag(
        self,
        name: str,
        *,
        queue: str | None = None,
        params: str | dict[str, Any] = "",
        labels: Sequence[str] | str | None = None,
        dag_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Enqueue a DAG run with explicit queue, params, labels, and optional dagRunId."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("DAG name is required")

        body: dict[str, Any] = {}
        param_str = _format_enqueue_params(params)
        if param_str:
            body["params"] = param_str
        if queue and queue.strip():
            body["queue"] = queue.strip()
        if dag_run_id and dag_run_id.strip():
            body["dagRunId"] = dag_run_id.strip()
        if labels:
            if isinstance(labels, str):
                clean_labels = [part.strip() for part in labels.split(",") if part.strip()]
            else:
                clean_labels = [str(lbl).strip() for lbl in labels if str(lbl).strip()]
            if clean_labels:
                body["labels"] = clean_labels

        encoded = quote(clean_name, safe="")
        resp = await self._client.post(f"api/v1/dags/{encoded}/enqueue", json=body)
        if resp.status_code >= 400:
            detail = resp.text.strip()[:400]
            log.warning(
                "Dagu enqueue %s failed (HTTP %d): %s",
                clean_name,
                resp.status_code,
                detail,
            )
        resp.raise_for_status()
        payload = resp.json() if resp.content else {}
        if not isinstance(payload, dict):
            payload = {}
        resolved_run_id = str(payload.get("dagRunId") or dag_run_id or "")
        return {
            "dagRunId": resolved_run_id,
            "name": clean_name,
            "queue": queue,
            "raw": payload,
        }

    async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any] | None:
        """Fetch a single DAG run detail dict from Dagu, returning None on HTTP 404."""
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        resp = await self._client.get(f"api/v1/dag-runs/{enc_name}/{enc_run}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict):
            return None
        details = data.get("dagRunDetails")
        if isinstance(details, dict):
            return details
        return data

    async def stop_dag_run(self, name: str, run_id: str) -> bool:
        """Terminate an active Dagu run via POST /api/v1/dag-runs/{name}/{dagRunId}/stop.

        Returns True when Dagu accepted the termination (2xx), or False when the run
        was already finished or missing (HTTP 400/404/409). Raises on transient/5xx errors.
        """
        enc_name = quote(name.strip(), safe="")
        enc_run = quote(run_id.strip(), safe="")
        if not enc_name or not enc_run:
            return False
        resp = await self._client.post(f"api/v1/dag-runs/{enc_name}/{enc_run}/stop")
        if resp.status_code in (400, 404, 409):
            log.info(
                "Dagu run %s/%s already stopped or missing (HTTP %d)",
                name,
                run_id,
                resp.status_code,
            )
            return False
        resp.raise_for_status()
        return True

    async def list_queues(self) -> dict[str, dict[str, int]]:
        """Query Dagu's /api/v1/queues endpoint and return per-queue running/queued counts."""
        resp = await self._client.get("api/v1/queues")
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        raw_queues = data.get("queues") if isinstance(data, dict) else None
        if not isinstance(raw_queues, list):
            return {}
        out: dict[str, dict[str, int]] = {}
        for item in raw_queues:
            if not isinstance(item, dict):
                continue
            qname = str(item.get("name") or "").strip()
            if not qname:
                continue
            out[qname] = _extract_queue_counts(item)
        return out

    async def queue_counts(self, queue: str) -> dict[str, int]:
        """Return running/queued/total counts for a named Dagu queue."""
        clean_q = queue.strip()
        queues = await self.list_queues()
        return queues.get(
            clean_q,
            {"running": 0, "queued": 0, "total": 0, "max_concurrency": 0},
        )
