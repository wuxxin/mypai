"""Stdio-to-Streamable-HTTP MCP bridge for Dagu's built-in /mcp endpoint (:22080).

Keeps omp/agent/mcp.json and gemini/config/mcp_config.json uniform (all stdio) and
zero-secret (reads DAGU_AUTH_BASIC_USERNAME / DAGU_AUTH_BASIC_PASSWORD from env).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

import httpx

DEFAULT_DAGU_MCP_URL = "http://127.0.0.1:22080/mcp"


def _extract_sse_messages(raw_text: str) -> list[str]:
    """Extract JSON-RPC payload lines from a text/event-stream response body."""
    messages: list[str] = []
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip() and data_lines:
            joined = "\n".join(data_lines).strip()
            if joined:
                messages.append(joined)
            data_lines.clear()
    if data_lines:
        joined = "\n".join(data_lines).strip()
        if joined:
            messages.append(joined)
    return messages


def _jsonrpc_error(req_id: Any, code: int, message: str) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": code, "message": message},
        }
    )


class DaguMcpProxy:
    """Forwards newline-delimited JSON-RPC from stdin to Dagu's Streamable HTTP /mcp."""

    def __init__(
        self,
        url: str,
        *,
        username: str = "mypai",
        password: str = "",
        client: httpx.Client | None = None,
    ) -> None:
        self._url = url
        self._session_id: str | None = None
        self._last_initialize_payload: bytes | None = None
        auth = httpx.BasicAuth(username, password) if password else None
        self._owns_client = client is None
        self._client = client or httpx.Client(
            auth=auth,
            timeout=httpx.Timeout(60.0, connect=5.0),
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def forward_line(self, raw_line: str) -> list[str]:
        """Forward one JSON-RPC line and return 0+ JSON-RPC response strings."""
        line = raw_line.strip()
        if not line:
            return []
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return [_jsonrpc_error(None, -32700, f"Parse error: {exc}")]

        req_id = parsed.get("id") if isinstance(parsed, dict) else None
        is_notification = isinstance(parsed, dict) and "id" not in parsed
        method = parsed.get("method") if isinstance(parsed, dict) else None
        payload_bytes = line.encode("utf-8")
        if method == "initialize":
            self._last_initialize_payload = payload_bytes

        def _post(body: bytes) -> httpx.Response:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if self._session_id:
                headers["Mcp-Session-Id"] = self._session_id
            return self._client.post(self._url, content=body, headers=headers)

        try:
            resp = _post(payload_bytes)
            # Recover transparently if Dagu restarted and invalidated our cached Mcp-Session-Id
            if resp.status_code == 404 and self._session_id and method != "initialize":
                self._session_id = None
                if self._last_initialize_payload is not None:
                    init_resp = _post(self._last_initialize_payload)
                    new_sid = init_resp.headers.get("mcp-session-id")
                    if new_sid:
                        self._session_id = new_sid
                    _post(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
                resp = _post(payload_bytes)
        except httpx.HTTPError as exc:
            if is_notification:
                return []
            return [_jsonrpc_error(req_id, -32000, f"Dagu MCP unreachable ({self._url}): {exc}")]

        sid = resp.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid

        if resp.status_code == 202 or not resp.content.strip():
            return []

        if resp.status_code >= 400:
            if is_notification:
                return []
            detail = resp.text.strip()[:300] or f"HTTP {resp.status_code}"
            return [
                _jsonrpc_error(req_id, -32001, f"Dagu MCP error ({resp.status_code}): {detail}")
            ]

        ctype = resp.headers.get("content-type", "").lower()
        if "text/event-stream" in ctype:
            return _extract_sse_messages(resp.text)

        return [resp.text.strip()]

    def run_stdio(self) -> None:
        try:
            for raw_line in sys.stdin:
                for out_line in self.forward_line(raw_line):
                    sys.stdout.write(out_line + "\n")
                    sys.stdout.flush()
        finally:
            self.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Stdio MCP bridge for Dagu (:22080/mcp)")
    parser.add_argument(
        "--url",
        default=os.environ.get("DAGU_MCP_URL", DEFAULT_DAGU_MCP_URL),
    )
    args = parser.parse_args(argv)
    proxy = DaguMcpProxy(
        args.url,
        username=os.environ.get("DAGU_AUTH_BASIC_USERNAME", "mypai"),
        password=os.environ.get("DAGU_AUTH_BASIC_PASSWORD", ""),
    )
    proxy.run_stdio()


if __name__ == "__main__":
    main()
