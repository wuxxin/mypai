"""Dagu HTTP API v1 workflow adapter backed by the shared ``DaguClient``."""

from __future__ import annotations

import asyncio
import logging
import shlex
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx

from mypai.gateway.config import GatewayConfig
from mypai.gateway.media import StagedAttachment
from mypai.http_clients import (
    DAGU_STATUS_QUEUED,
    DAGU_STATUS_RUNNING,
    DAGU_STATUS_WAITING,
    DaguClient,
)

log = logging.getLogger(__name__)

ACTIVE_STATUS_LABELS = frozenset({"running", "waiting", "queued"})
ACTIVE_STATUS_CODES = (DAGU_STATUS_RUNNING, DAGU_STATUS_WAITING, DAGU_STATUS_QUEUED)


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
        primary = str(attachments[0].file_path)
        tokens.append(f"INPUT_FILE={shlex.quote(primary)}")
        if len(attachments) > 1:
            joined = ":".join(str(a.file_path) for a in attachments)
            tokens.append(f"INPUT_FILES={shlex.quote(joined)}")
    return " ".join(tokens)


class DaguWorkflowTrigger:
    """WorkflowTrigger backed by Dagu's v1 REST API via ``DaguClient``."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        client: httpx.AsyncClient | None = None,
        dagu_client: DaguClient | None = None,
    ) -> None:
        self._cfg = config
        self._base = config.dagu_base_url.rstrip("/")
        self._owns_dagu = dagu_client is None
        self._dagu = dagu_client or DaguClient(
            base_url=self._base,
            username=config.dagu_auth_user,
            password=config.dagu_auth_password,
            timeout=15.0,
            client=client,
        )

    @property
    def dagu_client(self) -> DaguClient:
        return self._dagu

    async def close(self) -> None:
        if self._owns_dagu:
            await self._dagu.close()

    async def _fetch_dag_queue(self, name: str) -> str:
        try:
            detail = await self._dagu.get_dag(name)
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
        items = await self._dagu.list_dags(per_page=per_page)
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
            dags = await self._dagu.list_dags(per_page=50)
        except httpx.HTTPError as exc:
            log.warning("Dagu list_workflows failed: %s", exc)
            return f"⚠️ **Dagu unreachable** · {self._base}: {exc}"

        if not dags:
            return "⚡ **Workflows** · none found"

        parsed: list[dict[str, str]] = []
        missing_queue_idxs: list[int] = []
        for item in dags[:25]:
            file_name = str(item.get("fileName") or "")
            raw_dag = item.get("dag")
            dag_meta: dict[str, Any] = raw_dag if isinstance(raw_dag, dict) else {}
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
        """Enqueue a Dagu workflow run so global queues are strictly respected."""
        clean_name = name.strip()
        if not clean_name:
            return await self.list_workflows()

        param_str = _build_params_string(params, attachments)
        encoded = quote(clean_name, safe="")
        try:
            enqueued = await self._dagu.enqueue_dag(clean_name, params=param_str)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return f"⛔ **Not found** · workflow `{clean_name}` (use `/workflow list`)"
            log.warning("Dagu trigger '%s' failed: %s", clean_name, exc)
            return f"⚠️ **Trigger failed** · `{clean_name}`: {exc}"
        except httpx.HTTPError as exc:
            log.warning("Dagu trigger '%s' failed: %s", clean_name, exc)
            return f"⚠️ **Trigger failed** · `{clean_name}`: {exc}"

        run_id = str(enqueued.get("dagRunId") or "unknown")
        short_id = run_id[:8]
        run_url = f"{self._base}/dag-runs/{encoded}/{quote(run_id, safe='')}"
        param_note = f"\n• **Params:** `{param_str}`" if param_str else ""
        return f"⚡ **Started** `{clean_name}` · `{short_id}` ({run_url}){param_note}"

    async def list_dag_runs(
        self,
        *,
        status: int | None = None,
        name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query Dagu ``GET /api/v1/dag-runs`` (Dagu requires numeric ``status`` codes)."""
        return await self._dagu.list_dag_runs(status=status, name=name, limit=limit)

    async def active_runs(self) -> list[dict[str, Any]]:
        """Return currently running, waiting, or queued DAG runs for /status and Overview."""
        batches = await asyncio.gather(
            *(self._dagu.list_dag_runs(status=code, limit=50) for code in ACTIVE_STATUS_CODES),
            return_exceptions=True,
        )
        runs: list[dict[str, Any]] = []
        for batch in batches:
            if isinstance(batch, list):
                runs.extend(item for item in batch if isinstance(item, dict))
            elif isinstance(batch, Exception):
                log.debug("Dagu active_runs status query failed: %s", batch)

        active: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in runs:
            label = str(item.get("statusLabel") or "").lower()
            if label not in ACTIVE_STATUS_LABELS:
                continue
            wf_name = str(item.get("name") or "")
            run_id = str(item.get("dagRunId") or "")
            key = (wf_name, run_id)
            if key in seen:
                continue
            seen.add(key)
            entry: dict[str, Any] = {
                "name": wf_name,
                "dagRunId": run_id,
                "status": label,
            }
            if item.get("startedAt"):
                entry["startedAt"] = item["startedAt"]
            if item.get("workerId"):
                entry["workerId"] = item["workerId"]
            if isinstance(item.get("labels"), list) and item["labels"]:
                entry["labels"] = item["labels"]
            active.append(entry)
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
        """Resolve a waiting Dagu approval gate from Signal or UI.

        Returns True when Dagu accepted the resolution OR when the step was already
        resolved (e.g. via the Dagu Web UI first — HTTP 400/409). Raises on transient
        errors so ApprovalService's retry loop can retry.
        """
        if decision == "approved":
            inputs = {"note": note} if note else None
            resp = await self._dagu.approve_step(dag_name, dag_run_id, step_name, inputs=inputs)
        else:
            reason = note or f"Resolved via Principal Gateway ({decision})"
            resp = await self._dagu.reject_step(dag_name, dag_run_id, step_name, reason=reason)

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
        params: str | Mapping[str, Any] = "",
        labels: Sequence[str] | str | None = None,
        dag_run_id: str | None = None,
    ) -> dict[str, Any]:
        """Enqueue a DAG run with explicit queue, params, labels, and optional dagRunId."""
        try:
            return await self._dagu.enqueue_dag(
                name,
                queue=queue,
                params=params,
                labels=labels,
                dag_run_id=dag_run_id,
            )
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()[:400]
            log.warning(
                "Dagu enqueue %s failed (HTTP %d): %s",
                name,
                exc.response.status_code,
                detail,
            )
            raise

    async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any] | None:
        """Fetch a single DAG run detail dict from Dagu, returning None on HTTP 404."""
        return await self._dagu.get_dag_run(name, run_id)

    async def get_step_log(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        tail: int | None = None,
        head: int | None = None,
        offset: int | None = None,
        limit: int | None = None,
        stream: str | None = None,
    ) -> dict[str, Any] | None:
        """Read bounded step stdout/stderr logs via Dagu's read-only step log endpoint."""
        return await self._dagu.get_step_log(
            name,
            run_id,
            step_name,
            tail=tail,
            head=head,
            offset=offset,
            limit=limit,
            stream=stream,
        )

    async def stop_dag_run(self, name: str, run_id: str) -> bool:
        """Terminate an active Dagu run via POST /api/v1/dag-runs/{name}/{dagRunId}/stop."""
        return await self._dagu.stop_dag_run(name, run_id)

    async def complete_human_task(
        self,
        name: str,
        run_id: str,
        step_id: str,
        *,
        inputs: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        """Complete a Dagu ``action: human.task`` step with flat JSON inputs."""
        return await self._dagu.complete_human_task(name, run_id, step_id, inputs=inputs)

    async def push_back_human_task(
        self,
        name: str,
        run_id: str,
        step_id: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        expected_iteration: int | None = None,
    ) -> httpx.Response:
        """Push back a Dagu ``action: human.task`` step with optional optimistic iteration guard."""
        return await self._dagu.push_back_human_task(
            name,
            run_id,
            step_id,
            inputs=inputs,
            expected_iteration=expected_iteration,
        )

    async def resume_human_tasks(self, name: str, run_id: str) -> httpx.Response:
        """Resume pending human tasks on a Dagu run."""
        return await self._dagu.resume_human_tasks(name, run_id)

    async def approve_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        inputs: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        return await self._dagu.approve_step(name, run_id, step_name, inputs=inputs)

    async def reject_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        reason: str = "",
    ) -> httpx.Response:
        return await self._dagu.reject_step(name, run_id, step_name, reason=reason)

    async def push_back_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        feedback: str = "",
        inputs: Mapping[str, Any] | None = None,
    ) -> httpx.Response:
        return await self._dagu.push_back_step(
            name,
            run_id,
            step_name,
            feedback=feedback,
            inputs=inputs,
        )

    async def list_queues(self) -> dict[str, dict[str, int]]:
        """Query Dagu's /api/v1/queues endpoint and return per-queue running/queued counts."""
        raw_queues = await self._dagu.list_queues()
        out: dict[str, dict[str, int]] = {}
        for item in raw_queues:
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
