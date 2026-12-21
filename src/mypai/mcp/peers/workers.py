"""Persistent worker lifecycle (`omp-rpc`, `lifeos-rpc`, `agy-acp`) and single-shot output parsers."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError

from mypai.rpc.process import (
    RPC_STREAM_LIMIT_BYTES,
    OmpRpcTransport,
    extract_assistant_text,
    iso_utc,
)


@dataclass
class ManagedWorker:
    """A persistent omp-rpc, lifeos-rpc, or agy-acp worker spawned and owned by this peers-mcp."""

    peer_id: str
    harness: Literal["omp-rpc", "agy-acp", "lifeos-rpc"]
    cwd: str
    session_id: str
    title: str
    transport: OmpRpcTransport
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    status: str = "idle"
    last_text: str = ""
    last_error: str | None = None
    acp_session_id: str | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    _rpc_seq: int = 0
    _pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    _turn_done: asyncio.Future[dict[str, Any]] | None = None
    _turn_req_id: str | None = None
    _stream_chunks: list[str] = field(default_factory=list)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def proc(self) -> asyncio.subprocess.Process | None:
        return self.transport.proc

    def snapshot(self) -> dict[str, Any]:
        rc = self.transport.returncode
        effective_status = "exited" if rc is not None else self.status
        snap: dict[str, Any] = {
            "peer_id": self.peer_id,
            "harness": self.harness,
            "pid": self.transport.pid,
            "cwd": self.cwd,
            "session_id": self.session_id,
            "acp_session_id": self.acp_session_id,
            "title": self.title,
            "status": effective_status,
            "returncode": rc,
            "started_at": iso_utc(self.created_at),
            "uptime_s": round((datetime.now(timezone.utc) - self.created_at).total_seconds(), 1),
            "last_text_preview": self.last_text[:200],
        }
        err = self.last_error or self.transport.last_error
        if err:
            snap["last_error"] = err
        return snap


class ManagedPeerManager:
    """Spawns, steers, aborts, and stops owned `omp --mode rpc`, `lifeos --rpc`, and `agy acp` workers."""

    def __init__(
        self,
        *,
        omp_bin: str | None = None,
        agy_bin: str | None = None,
        lifeos_bin: str | None = None,
    ) -> None:
        self._omp_bin = omp_bin
        self._agy_bin = agy_bin
        self._lifeos_bin = lifeos_bin
        self.workers: dict[str, ManagedWorker] = {}

    def _resolve_omp(self) -> str:
        path = self._omp_bin or shutil.which("omp")
        if not path:
            raise ToolError("omp executable not found on PATH")
        return path

    def _resolve_lifeos(self) -> str:
        path = (
            self._lifeos_bin
            or os.environ.get("MYPAI_LIFEOS_BIN", "").strip()
            or shutil.which("lifeos")
        )
        if not path:
            candidate = Path.home() / ".local" / "bin" / "lifeos"
            if candidate.is_file():
                path = str(candidate)
        if not path:
            raise ToolError("lifeos executable not found on PATH")
        return path

    def _resolve_ephemeral_omp_cmd(self) -> list[str]:
        """Return command prefix for one-shot omp runs (`omp-call --local --ephemeral`)."""
        if self._omp_bin:
            return [self._omp_bin]
        path = shutil.which("omp-call")
        if not path:
            raise ToolError("omp-call executable not found on PATH")
        return [path, "--local", "--ephemeral"]

    def _resolve_agy(self) -> str:
        path = self._agy_bin or shutil.which("agy") or os.environ.get("PI_AGY_PATH", "/usr/bin/agy")
        if not path or not Path(path).exists():
            raise ToolError(f"agy executable not found: {path}")
        return path

    def _resolve_ephemeral_agy_cmd(self) -> list[str]:
        """Return command prefix for one-shot agy runs (`agy-call --ephemeral`)."""
        if self._agy_bin:
            return [self._agy_bin]
        path = shutil.which("agy-call")
        if not path:
            raise ToolError("agy-call executable not found on PATH")
        return [path, "--ephemeral"]

    async def spawn(
        self,
        *,
        harness: Literal["omp-rpc", "agy-acp", "lifeos-rpc"],
        cwd: Path,
        model: str = "",
        thinking: str = "",
        session_id: str = "",
        title: str = "",
    ) -> ManagedWorker:
        sid = session_id.strip() or str(uuid.uuid4())
        peer_id = f"{harness}-{sid[:8]}"
        while peer_id in self.workers:
            peer_id = f"{harness}-{uuid.uuid4().hex[:8]}"

        env = dict(os.environ)
        env["LIFEOS_NOTIFICATION_CHANNEL"] = "headless"
        if harness == "omp-rpc":
            cmd = [
                self._resolve_omp(),
                "--mode",
                "rpc",
                "--no-session",
                "--no-title",
                "--no-judge",
                "--no-spotlight",
                "--only-mcp=local-tools",
                f"--session-id={sid}",
                "--cwd",
                str(cwd),
            ]
            if model.strip():
                cmd.append(f"--model={model.strip()}")
            if thinking.strip():
                cmd.append(f"--thinking={thinking.strip()}")
        elif harness == "lifeos-rpc":
            cmd = [
                self._resolve_lifeos(),
                "--rpc",
                "--quiet",
                "--cwd",
                str(cwd),
                "--session-id",
                sid,
                "--peers-role",
                "peer",
                "--no-session",
                "--no-title",
                "--no-judge",
                "--no-spotlight",
                "--only-mcp=local-tools",
            ]
            if title.strip():
                cmd.extend(["--name", title.strip()])
            if model.strip():
                cmd.append(f"--model={model.strip()}")
            if thinking.strip():
                cmd.append(f"--thinking={thinking.strip()}")
            env["OMP_VOICE"] = "0"
        else:
            cmd = [self._resolve_agy(), "acp"]

        worker_ref: list[ManagedWorker] = []

        def _on_frame(msg: dict[str, Any]) -> None:
            if not worker_ref:
                return
            w = worker_ref[0]
            if w.harness == "agy-acp":
                self._handle_acp_frame(w, msg)
            else:
                self._handle_omp_rpc_frame(w, msg)

        def _on_exit(rc: int | None, reader_error: str | None) -> None:
            if not worker_ref:
                return
            w = worker_ref[0]
            if reader_error:
                w.last_error = reader_error
            w.status = "exited"
            for fut in w._pending_rpc.values():
                if not fut.done():
                    fut.set_exception(RuntimeError(f"worker {w.peer_id} exited"))
            w._pending_rpc.clear()
            if w._turn_done is not None and not w._turn_done.done():
                exit_result: dict[str, Any] = {
                    "text": w.last_text,
                    "status": "exited",
                    "returncode": rc,
                }
                if w.last_error:
                    exit_result["error"] = w.last_error
                w._turn_done.set_result(exit_result)

        transport = OmpRpcTransport(
            name=peer_id,
            on_frame=_on_frame,
            on_exit=_on_exit,
            stream_limit_bytes=RPC_STREAM_LIMIT_BYTES,
        )
        worker = ManagedWorker(
            peer_id=peer_id,
            harness=harness,
            cwd=str(cwd),
            session_id=sid,
            title=title.strip() or peer_id,
            transport=transport,
        )
        worker_ref.append(worker)
        await transport.start(cmd, cwd=cwd, env=env, headless_notifications=True)
        self.workers[peer_id] = worker

        if harness == "agy-acp":
            try:
                await self._init_acp(worker)
            except BaseException:
                self.workers.pop(peer_id, None)
                await transport.terminate()
                raise
        return worker

    async def _init_acp(self, worker: ManagedWorker) -> None:
        await self._acp_call(
            worker,
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "peers-mcp", "version": "1.0.0"},
            },
            timeout_s=15.0,
        )
        res = await self._acp_call(
            worker,
            "session/new",
            {"cwd": worker.cwd, "mcpServers": []},
            timeout_s=15.0,
        )
        acp_sid = res.get("sessionId")
        if not acp_sid:
            raise ToolError(f"agy acp session/new returned no sessionId: {res}")
        worker.acp_session_id = str(acp_sid)

    async def _acp_call(
        self,
        worker: ManagedWorker,
        method: str,
        params: dict[str, Any],
        *,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        worker._rpc_seq += 1
        req_id = worker._rpc_seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        worker._pending_rpc[req_id] = fut

        frame = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        await worker.transport.send_json(frame)
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
        except TimeoutError as exc:
            worker._pending_rpc.pop(req_id, None)
            raise ToolError(f"ACP {method} timed out after {timeout_s}s") from exc
        if "error" in resp:
            raise ToolError(f"ACP {method} error: {resp['error']}")
        result = resp.get("result")
        return result if isinstance(result, dict) else {"value": result}

    def _handle_acp_frame(self, worker: ManagedWorker, msg: dict[str, Any]) -> None:
        if "id" in msg and ("result" in msg or "error" in msg):
            req_id = msg["id"]
            if isinstance(req_id, int):
                fut = worker._pending_rpc.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
            return
        if msg.get("method") == "session/update":
            params = msg.get("params") or {}
            update = params.get("update") if isinstance(params, dict) else None
            if isinstance(update, dict):
                content = update.get("content")
                if (
                    isinstance(content, dict)
                    and content.get("type") == "text"
                    and content.get("text")
                ):
                    worker._stream_chunks.append(str(content["text"]))
                    worker.last_text = "".join(worker._stream_chunks)

    def _handle_omp_rpc_frame(self, worker: ManagedWorker, msg: dict[str, Any]) -> None:
        ev_type = msg.get("type")
        if ev_type == "message_end":
            m = msg.get("message")
            if isinstance(m, dict) and m.get("role") == "assistant":
                text = extract_assistant_text(m.get("content"))
                if text:
                    worker.last_text = text
        elif ev_type == "prompt_result":
            req_id = msg.get("id")
            if worker._turn_req_id and req_id and req_id != worker._turn_req_id:
                return
            was_running = worker.status == "running"
            worker.status = "idle"
            worker._turn_req_id = None
            raw_err = msg.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            entry: dict[str, Any] = {
                "text": worker.last_text,
                "status": str(msg.get("status") or "completed").lower(),
                "received_at": iso_utc(datetime.now(timezone.utc)),
            }
            if err:
                entry["error"] = str(err)
            if was_running:
                worker.messages.append(entry)
            if worker._turn_done is not None and not worker._turn_done.done():
                worker._turn_done.set_result(entry)
        elif ev_type == "agent_end":
            if msg.get("isTerminal") is False:
                return
            was_running = worker.status == "running"
            worker.status = "idle"
            worker._turn_req_id = None
            entry = {
                "text": worker.last_text,
                "status": "completed",
                "received_at": iso_utc(datetime.now(timezone.utc)),
            }
            if was_running:
                worker.messages.append(entry)
            if worker._turn_done is not None and not worker._turn_done.done():
                worker._turn_done.set_result(entry)
        elif ev_type == "response" and msg.get("success") is False:
            req_id = msg.get("id")
            if worker._turn_req_id and req_id == worker._turn_req_id:
                worker.status = "idle"
                worker._turn_req_id = None
                entry = {
                    "text": worker.last_text,
                    "status": "error",
                    "error": str(msg.get("error") or "RPC error"),
                    "received_at": iso_utc(datetime.now(timezone.utc)),
                }
                worker.messages.append(entry)
                if worker._turn_done is not None and not worker._turn_done.done():
                    worker._turn_done.set_result(entry)

    async def send(
        self,
        *,
        peer_id: str,
        message: str,
        mode: Literal["prompt", "steer", "follow_up"] = "steer",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(f"Unknown managed worker: {peer_id}")

        async with worker._send_lock:
            if not worker.transport.is_running:
                raise ToolError(f"Worker {peer_id} is no longer running")

            if worker.harness == "agy-acp":
                if not worker.acp_session_id:
                    raise ToolError(f"ACP worker {peer_id} has no active session")
                worker.status = "running"
                worker._stream_chunks.clear()
                worker.last_text = ""
                try:
                    res = await self._acp_call(
                        worker,
                        "session/prompt",
                        {
                            "sessionId": worker.acp_session_id,
                            "prompt": [{"type": "text", "text": message}],
                        },
                        timeout_s=timeout_s,
                    )
                finally:
                    worker.status = "idle"
                text = worker.last_text or str(res.get("text", ""))
                worker.messages.append(
                    {"text": text, "received_at": iso_utc(datetime.now(timezone.utc))}
                )
                return {
                    "target": peer_id,
                    "status": "completed",
                    "stop_reason": res.get("stopReason", "end_turn"),
                    "text": text,
                }

            rpc_type = mode if worker.status == "running" else "prompt"
            if mode == "prompt":
                rpc_type = "prompt"
            if rpc_type == "prompt":
                worker.last_text = ""
            worker._rpc_seq += 1
            req_id = f"req-{worker._rpc_seq}"
            worker._turn_req_id = req_id
            worker.status = "running"
            if wait_reply:
                worker._turn_done = asyncio.get_running_loop().create_future()

            await worker.transport.send_json({"id": req_id, "type": rpc_type, "message": message})

            if not wait_reply:
                return {"target": peer_id, "dispatched": rpc_type, "status": "running"}

            assert worker._turn_done is not None
            turn_done = worker._turn_done
            timed_out = False
            try:
                done = await asyncio.wait_for(asyncio.shield(turn_done), timeout=timeout_s)
                resp: dict[str, Any] = {
                    "target": peer_id,
                    "dispatched": rpc_type,
                    "status": str(done.get("status") or "completed").lower(),
                    "text": done.get("text", ""),
                }
                if done.get("error"):
                    resp["error"] = done["error"]
                return resp
            except TimeoutError:
                timed_out = True
                return {
                    "target": peer_id,
                    "dispatched": rpc_type,
                    "status": "running",
                    "partial_text": worker.last_text,
                    "text": worker.last_text,
                }
            finally:
                worker._turn_done = None
                if not timed_out:
                    worker._turn_req_id = None

    async def abort(self, peer_id: str) -> dict[str, Any]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(
                f"Cannot abort '{peer_id}': only managed workers spawned by this peers-mcp "
                "instance can be aborted (external terminal sessions are protected)."
            )
        if not worker.transport.is_running:
            return {"peer_id": peer_id, "aborted": False, "reason": "already exited"}

        if worker.harness == "agy-acp":
            if worker.acp_session_id:
                await worker.transport.send_json(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": worker.acp_session_id},
                    }
                )
            return {"peer_id": peer_id, "aborted": True}

        await worker.transport.send_json({"type": "abort"})
        return {"peer_id": peer_id, "aborted": True}

    async def stop(self, peer_id: str) -> dict[str, Any]:
        worker = self.workers.pop(peer_id, None)
        if worker is None:
            raise ToolError(
                f"Cannot stop '{peer_id}': only managed workers spawned by this peers-mcp "
                "instance can be stopped (external terminal sessions are protected)."
            )
        rc = await worker.transport.shutdown_eof(eof_timeout=2.0, term_timeout=3.0)
        return {"peer_id": peer_id, "stopped": True, "returncode": rc}

    async def stop_all(self) -> None:
        for pid in list(self.workers.keys()):
            try:
                await self.stop(pid)
            except Exception:
                pass

    def read_worker_messages(self, peer_id: str, *, clear: bool = True) -> list[dict[str, Any]]:
        worker = self.workers.get(peer_id)
        if worker is None:
            raise ToolError(f"Unknown managed worker: {peer_id}")
        items = list(worker.messages)
        if clear:
            worker.messages.clear()
        return items


def parse_omp_json_stdout(raw_stdout: str) -> dict[str, Any]:
    """Parse `omp -p --mode=json` NDJSON into a uniform result."""
    assistant_text = ""
    model_name = ""
    stop_reason = ""
    error_message = ""
    usage_totals = {"input": 0, "output": 0, "cache_read": 0}

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev_type == "error":
            error_message = str(ev.get("error") or ev.get("message") or "Unknown error")
        elif ev_type == "message_end":
            msg = ev.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = extract_assistant_text(msg.get("content"))
                if text:
                    assistant_text = text
                prov = msg.get("provider", "")
                mod = msg.get("model", "")
                if prov and mod and "/" not in mod:
                    model_name = f"{prov}/{mod}"
                elif mod:
                    model_name = str(mod)
                if msg.get("stopReason"):
                    stop_reason = str(msg["stopReason"])
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    usage_totals["input"] += int(usage.get("input", 0) or 0)
                    usage_totals["output"] += int(usage.get("output", 0) or 0)
                    usage_totals["cache_read"] += int(usage.get("cacheRead", 0) or 0)

    return {
        "text": assistant_text,
        "model": model_name,
        "stop_reason": stop_reason,
        "error": error_message,
        "usage": usage_totals,
    }


def parse_agy_stream_json_stdout(raw_stdout: str) -> dict[str, Any]:
    """Parse `agy -p --output-format stream-json` NDJSON into the same uniform result."""
    chunks: list[str] = []
    final_text = ""
    model_name = ""
    stop_reason = ""
    error_message = ""
    session_id = ""
    usage_totals = {"input": 0, "output": 0, "cache_read": 0}

    for line in raw_stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev_type = ev.get("type")
        if ev.get("session_id"):
            session_id = str(ev["session_id"])
        if ev_type == "system" and ev.get("model"):
            model_name = str(ev["model"])
        elif ev_type == "assistant":
            msg = ev.get("message")
            if isinstance(msg, dict):
                if msg.get("model"):
                    model_name = str(msg["model"])
                text = extract_assistant_text(msg.get("content"))
                if text:
                    chunks.append(text)
        elif ev_type == "result":
            if ev.get("is_error"):
                error_message = str(ev.get("error") or ev.get("result") or "agy error")
            elif ev.get("result"):
                final_text = str(ev["result"])
            if ev.get("stop_reason"):
                stop_reason = str(ev["stop_reason"])
            usage = ev.get("usage")
            if isinstance(usage, dict):
                usage_totals["input"] = int(usage.get("input_tokens", 0) or 0)
                usage_totals["output"] = int(usage.get("output_tokens", 0) or 0)
                usage_totals["cache_read"] = int(usage.get("cache_read_input_tokens", 0) or 0)
        elif ev_type == "error":
            error_message = str(ev.get("error") or ev.get("message") or "agy error")

    return {
        "text": final_text or "".join(chunks),
        "model": model_name,
        "stop_reason": stop_reason or ("error" if error_message else "end_turn"),
        "error": error_message,
        "session_id": session_id,
        "usage": usage_totals,
    }
