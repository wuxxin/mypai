"""Compatibility re-export of shared `mypai.rpc.process` primitives for gateway modules."""

from __future__ import annotations

from mypai.rpc.process import (
    RPC_SHUTDOWN_DEADLINE_S,
    RPC_STREAM_LIMIT_BYTES,
    RPC_UNHANDLED_DIALOG_METHODS,
    FrameHandler,
    IdleHandler,
    OmpRpcProcess,
    OmpRpcTransport,
    UnexpectedExitHandler,
    default_omp_history_db,
    extract_assistant_text,
    extract_session_id_from_file,
    is_rpc_approval_select,
    iso_utc,
    pick_approval_select_option,
    read_omp_session_titles,
)

__all__ = [
    "RPC_SHUTDOWN_DEADLINE_S",
    "RPC_STREAM_LIMIT_BYTES",
    "RPC_UNHANDLED_DIALOG_METHODS",
    "FrameHandler",
    "IdleHandler",
    "OmpRpcProcess",
    "OmpRpcTransport",
    "UnexpectedExitHandler",
    "default_omp_history_db",
    "extract_assistant_text",
    "extract_session_id_from_file",
    "is_rpc_approval_select",
    "iso_utc",
    "pick_approval_select_option",
    "read_omp_session_titles",
]
