"""Unit tests for the shared async omp daemon.sock client (`mypai.omp_mesh`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from mypai.omp_mesh import (
    OmpMeshClient,
    OmpMeshConnectionError,
    OmpMeshTimeoutError,
    close_stream_writer,
    discover_daemon_socket,
    open_mesh_session,
    probe_mesh_peers,
    push_mesh_message,
    read_json_line,
    resolve_daemon_dir,
    write_json_line,
)

HandlerFn = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def _start_unix_server(
    daemon_dir: Path,
    handler: HandlerFn,
    *,
    token: str = "mesh-secret",
) -> asyncio.AbstractServer:
    daemon_dir.mkdir(parents=True, exist_ok=True)
    (daemon_dir / "token").write_text(token + "\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"
    return await asyncio.start_unix_server(handler, path=str(sock_path))


def test_discover_daemon_socket_and_env_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing directory -> None
    missing = tmp_path / "missing"
    assert discover_daemon_socket(missing) is None

    # Env override resolution
    env_dir = tmp_path / "env-daemon"
    monkeypatch.setenv("OMP_DAEMON_DIR", str(env_dir))
    assert resolve_daemon_dir() == env_dir.resolve()
    assert resolve_daemon_dir(tmp_path / "explicit") == (tmp_path / "explicit").resolve()

    # Token present without socket -> None
    env_dir.mkdir()
    (env_dir / "token").write_text("tok-1\n", encoding="utf-8")
    assert discover_daemon_socket(env_dir) is None

    # Socket present with empty token -> None
    (env_dir / "daemon.sock").write_text("", encoding="utf-8")
    (env_dir / "token").write_text("   \n", encoding="utf-8")
    assert discover_daemon_socket(env_dir) is None

    # Socket + non-empty token -> DaemonSocketInfo
    (env_dir / "token").write_text("  valid-tok \n", encoding="utf-8")
    info = discover_daemon_socket()
    assert info is not None
    assert info.daemon_dir == env_dir.resolve()
    assert info.sock_path == env_dir.resolve() / "daemon.sock"
    assert info.token == "valid-tok"


@pytest.mark.asyncio
async def test_json_line_framing_edge_cases(tmp_path: Path) -> None:
    daemon_dir = tmp_path / "framing"
    daemon_dir.mkdir()
    sock_path = daemon_dir / "daemon.sock"

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            eof, req = await read_json_line(reader, timeout_s=2.0)
            assert eof is False
            assert req == {"ping": 1}
            # Send blank line, malformed JSON, JSON array (non-dict), then valid dict
            writer.write(b"\nnot-json\n[1, 2, 3]\n")
            await write_json_line(writer, {"pong": True})
        finally:
            await close_stream_writer(writer)

    srv = await asyncio.start_unix_server(_handler, path=str(sock_path))
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock_path))
        await write_json_line(writer, {"ping": 1})

        assert await read_json_line(reader, timeout_s=2.0) == (False, None)  # blank
        assert await read_json_line(reader, timeout_s=2.0) == (False, None)  # bad json
        assert await read_json_line(reader, timeout_s=2.0) == (False, None)  # non-dict
        assert await read_json_line(reader, timeout_s=2.0) == (False, {"pong": True})
        assert await read_json_line(reader, timeout_s=2.0) == (True, None)  # EOF
    finally:
        await close_stream_writer(writer)
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_open_mesh_session_open_if_missing_and_errors(tmp_path: Path) -> None:
    # 1. Missing socket raises OmpMeshConnectionError
    with pytest.raises(OmpMeshConnectionError, match="not found"):
        await open_mesh_session(tmp_path / "nope")

    # 2. Server rejects hello with error
    err_dir = tmp_path / "auth-err"

    async def _reject_hello(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()
            await write_json_line(writer, {"v": 1, "error": "invalid token"})
        finally:
            await close_stream_writer(writer)

    srv_err = await _start_unix_server(err_dir, _reject_hello)
    try:
        with pytest.raises(OmpMeshConnectionError, match="invalid token"):
            await open_mesh_session(err_dir)
    finally:
        srv_err.close()
        await srv_err.wait_closed()

    # 3. Handshake timeout raises OmpMeshTimeoutError
    hang_dir = tmp_path / "hang"
    hang_release = asyncio.Event()

    async def _hang_welcome(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()
            await hang_release.wait()
        finally:
            await close_stream_writer(writer)

    srv_hang = await _start_unix_server(hang_dir, _hang_welcome)
    try:
        with pytest.raises(OmpMeshTimeoutError, match="welcome"):
            await open_mesh_session(hang_dir, connect_timeout_s=0.1, io_timeout_s=0.1)
    finally:
        hang_release.set()
        srv_hang.close()
        await srv_hang.wait_closed()

    # 4. Room missing -> open_if_missing=False fails, open_if_missing=True opens & re-attaches
    open_dir = tmp_path / "open-room"
    ops_seen: list[str] = []

    async def _open_room_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readline()  # hello
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 777}})
            raw1 = await reader.readline()
            if not raw1:
                return
            req1 = json.loads(raw1.decode("utf-8"))
            ops_seen.append(str(req1.get("op")))
            await write_json_line(writer, {"id": req1["id"], "ok": False, "error": "not open"})

            raw2 = await reader.readline()
            if not raw2:
                return
            req2 = json.loads(raw2.decode("utf-8"))
            ops_seen.append(str(req2.get("op")))
            await write_json_line(writer, {"id": req2["id"], "ok": True})

            raw3 = await reader.readline()
            if not raw3:
                return
            req3 = json.loads(raw3.decode("utf-8"))
            ops_seen.append(str(req3.get("op")))
            await write_json_line(writer, {"id": req3["id"], "ok": True})
        finally:
            await close_stream_writer(writer)

    srv_open = await _start_unix_server(open_dir, _open_room_handler)
    try:
        with pytest.raises(OmpMeshConnectionError, match="daemon attach failed"):
            await open_mesh_session(open_dir, open_if_missing=False)

        ops_seen.clear()
        reader, writer, welcome = await open_mesh_session(open_dir, open_if_missing=True)
        try:
            assert welcome["daemon"]["pid"] == 777
            assert ops_seen == ["attach", "open", "attach"]
        finally:
            await close_stream_writer(writer)
            del reader
    finally:
        srv_open.close()
        await srv_open.wait_closed()


@pytest.mark.asyncio
async def test_probe_mesh_peers_filtering_noise_and_timeout(tmp_path: Path) -> None:
    assert await probe_mesh_peers(tmp_path / "missing") == []

    daemon_dir = tmp_path / "probe"

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            hello = json.loads((await reader.readline()).decode("utf-8"))
            assert hello["client"]["build"] == "test-probe"
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 1}})
            attach = json.loads((await reader.readline()).decode("utf-8"))
            await write_json_line(writer, {"id": attach["id"], "ok": True})
            # Send unrelated frame + garbage before roster
            writer.write(b"not-valid-json\n")
            await write_json_line(writer, {"t": "notice", "msg": "ignore"})
            await write_json_line(
                writer,
                {
                    "t": "roster",
                    "peers": [
                        {"pid": 9001, "title": "self-peer"},
                        {"pid": 9002, "title": "other-peer"},
                    ],
                },
            )
        finally:
            await close_stream_writer(writer)

    srv = await _start_unix_server(daemon_dir, _handler)
    try:
        filtered = await probe_mesh_peers(
            daemon_dir, build_label="test-probe", my_pid=9001, exclude_self=True
        )
        assert filtered == [{"pid": 9002, "title": "other-peer"}]

        unfiltered = await probe_mesh_peers(
            daemon_dir, build_label="test-probe", my_pid=9001, exclude_self=False
        )
        assert len(unfiltered) == 2
    finally:
        srv.close()
        await srv.wait_closed()

    # Roster timeout returns []
    silent_dir = tmp_path / "silent-probe"
    release = asyncio.Event()

    async def _silent_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 1}})
            attach = json.loads((await reader.readline()).decode("utf-8"))
            await write_json_line(writer, {"id": attach["id"], "ok": True})
            await release.wait()
        finally:
            await close_stream_writer(writer)

    srv_silent = await _start_unix_server(silent_dir, _silent_handler)
    try:
        assert await probe_mesh_peers(silent_dir, roster_timeout_s=0.05) == []
    finally:
        release.set()
        srv_silent.close()
        await srv_silent.wait_closed()


@pytest.mark.asyncio
async def test_push_mesh_message_validation_receipt_and_timeout(tmp_path: Path) -> None:
    assert await push_mesh_message(tmp_path / "missing", to_pid=100, body="hi") is None
    assert await push_mesh_message(tmp_path / "missing", to_pid=0, body="hi") is None
    assert await push_mesh_message(tmp_path / "missing", to_pid=100, body="   ") is None

    daemon_dir = tmp_path / "push"
    seen: list[dict[str, Any]] = []

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            seen.append(json.loads((await reader.readline()).decode("utf-8")))
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 1}})
            attach = json.loads((await reader.readline()).decode("utf-8"))
            seen.append(attach)
            await write_json_line(writer, {"id": attach["id"], "ok": True})
            # Unrelated frame before send/receipt
            await write_json_line(writer, {"t": "roster", "peers": []})
            send_msg = json.loads((await reader.readline()).decode("utf-8"))
            seen.append(send_msg)
            # Wrong-id receipt should be ignored
            await write_json_line(
                writer,
                {"t": "receipt", "id": "wrong-id", "receipt": {"outcome": "ignored"}},
            )
            await write_json_line(
                writer,
                {
                    "t": "receipt",
                    "id": send_msg["id"],
                    "receipt": {"to": send_msg["to"], "outcome": "delivered"},
                },
            )
        finally:
            await close_stream_writer(writer)

    srv = await _start_unix_server(daemon_dir, _handler)
    try:
        receipt = await push_mesh_message(
            daemon_dir,
            to_pid=5555,
            body="unparked answer",
            to_agent="Main",
            sender_name="mypai-gateway",
        )
        assert receipt == {"to": "Main", "outcome": "delivered"}
        assert len(seen) == 3
        assert seen[2]["toPid"] == 5555
        assert seen[2]["body"] == "unparked answer"
    finally:
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_omp_mesh_client_concurrent_request_response_matching(tmp_path: Path) -> None:
    """Concurrent send() calls with out-of-order receipts & replies match cleanly."""
    daemon_dir = tmp_path / "concurrent"
    pending_sends: list[dict[str, Any]] = []
    two_received = asyncio.Event()
    acks_from_client: list[dict[str, Any]] = []

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()  # hello
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 321}})
            attach = json.loads((await reader.readline()).decode("utf-8"))
            await write_json_line(writer, {"id": attach["id"], "ok": True})
            await write_json_line(
                writer,
                {
                    "t": "roster",
                    "peers": [
                        {"pid": 1001, "title": "alpha"},
                        {"pid": 1002, "title": "beta"},
                    ],
                },
            )

            while True:
                raw = await reader.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("t") == "send":
                    pending_sends.append(msg)
                    if len(pending_sends) == 2:
                        two_received.set()
                        # Respond in REVERSE order for both receipts and deliver replies!
                        for item in reversed(pending_sends):
                            await write_json_line(
                                writer,
                                {
                                    "t": "receipt",
                                    "id": item["id"],
                                    "receipt": {
                                        "to": item["to"],
                                        "outcome": "delivered",
                                        "echo_pid": item["toPid"],
                                    },
                                },
                            )
                        for idx, item in enumerate(reversed(pending_sends), start=1):
                            await write_json_line(
                                writer,
                                {
                                    "t": "deliver",
                                    "id": f"del-{idx}",
                                    "fromPid": item["toPid"],
                                    "from": f"peer-{item['toPid']}",
                                    "to": item["from"],
                                    "body": f"reply-from-{item['toPid']}:{item['body']}",
                                },
                            )
                elif msg.get("t") == "receipt":
                    acks_from_client.append(msg)
        finally:
            await close_stream_writer(writer)

    srv = await _start_unix_server(daemon_dir, _handler)
    client = OmpMeshClient(daemon_dir=daemon_dir, title="coord", my_pid=9999)
    try:
        peers = await client.list_peers()
        assert [p["pid"] for p in peers] == [1001, 1002]
        assert client.daemon_info == {"pid": 321}

        r1, r2 = await asyncio.gather(
            client.send(to_pid=1001, body="first", wait_reply=True, timeout_s=5.0),
            client.send(
                to_pid=1002, body="second", subagent="scout", wait_reply=True, timeout_s=5.0
            ),
        )
        assert r1["target"] == "pid:1001"
        assert r1["receipt"]["echo_pid"] == 1001
        assert r1["text"] == "reply-from-1001:first"

        assert r2["target"] == "pid:1002/scout"
        assert r2["receipt"]["echo_pid"] == 1002
        assert r2["text"] == "reply-from-1002:second"

        # Inbox keeps both messages until cleared, and client sent delivery receipts back
        peeked = client.read_inbox(clear=False)
        assert len(peeked) == 2
        drained = client.read_inbox(clear=True)
        assert len(drained) == 2
        assert client.read_inbox() == []

        await asyncio.sleep(0.02)
        assert {a["id"] for a in acks_from_client} == {"del-1", "del-2"}
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()


@pytest.mark.asyncio
async def test_omp_mesh_client_timeouts_failed_receipt_and_disconnect(tmp_path: Path) -> None:
    daemon_dir = tmp_path / "edge"
    mode = {"action": "failed_receipt"}

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readline()  # hello
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 1}})
            attach = json.loads((await reader.readline()).decode("utf-8"))
            await write_json_line(writer, {"id": attach["id"], "ok": True})
            await write_json_line(
                writer, {"t": "peer", "peer": {"pid": 2001, "title": "dynamic-peer"}}
            )

            while True:
                raw = await reader.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("t") != "send":
                    continue
                act = mode["action"]
                if act == "failed_receipt":
                    await write_json_line(
                        writer,
                        {
                            "t": "receipt",
                            "id": msg["id"],
                            "receipt": {"outcome": "failed", "reason": "unknown peer"},
                        },
                    )
                elif act == "reply_timeout":
                    await write_json_line(
                        writer,
                        {
                            "t": "receipt",
                            "id": msg["id"],
                            "receipt": {"outcome": "delivered"},
                        },
                    )
                elif act == "receipt_timeout":
                    pass
                elif act == "drop_immediately":
                    break
        finally:
            await close_stream_writer(writer)

    srv = await _start_unix_server(daemon_dir, _handler)
    client = OmpMeshClient(daemon_dir=daemon_dir, title="edge-client", my_pid=8888)
    try:
        assert await client.ensure_connected() is True
        assert 2001 in client.peers

        # 1. Failed receipt short-circuits without waiting for reply
        res_fail = await client.send(to_pid=2001, body="hi", wait_reply=True, timeout_s=2.0)
        assert res_fail["status"] == "failed"
        assert client._reply_waiters.get(2001, []) == []

        # 2. Reply timeout returns reply_timed_out=True and cleans up waiter
        mode["action"] = "reply_timeout"
        res_rto = await client.send(to_pid=2001, body="hi", wait_reply=True, timeout_s=0.1)
        assert res_rto["reply"] is None
        assert res_rto["reply_timed_out"] is True
        assert client._reply_waiters.get(2001, []) == []

        # 3. Receipt timeout raises OmpMeshTimeoutError and cleans up both waiter maps
        mode["action"] = "receipt_timeout"
        with pytest.raises(OmpMeshTimeoutError, match="receipt"):
            await client.send(to_pid=2001, body="hi", wait_reply=True, timeout_s=0.1)
        assert client._receipt_waiters == {}
        assert client._reply_waiters.get(2001, []) == []

        # 4. Mid-flight disconnect unblocks receipt waiter with RuntimeError
        mode["action"] = "drop_immediately"
        with pytest.raises(RuntimeError, match="disconnected"):
            await client.send(to_pid=2001, body="hi", wait_reply=False, timeout_s=2.0)
        assert client.connected is False
        assert client._receipt_waiters == {}
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()
