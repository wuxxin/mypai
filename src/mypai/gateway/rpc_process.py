"""Compatibility re-export of shared `mypai.rpc.process` primitives for gateway modules."""

from __future__ import annotations

from mypai.rpc.process import (
    RPC_STREAM_LIMIT_BYTES,
    FrameHandler,
    IdleHandler,
    OmpRpcProcess,
    OmpRpcTransport,
    UnexpectedExitHandler,
    extract_assistant_text,
    iso_utc,
)

__all__ = [
    "RPC_STREAM_LIMIT_BYTES",
    "FrameHandler",
    "IdleHandler",
    "OmpRpcProcess",
    "OmpRpcTransport",
    "UnexpectedExitHandler",
    "extract_assistant_text",
    "iso_utc",
]
