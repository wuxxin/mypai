"""Unit tests for `mypai.cli.codex_shim` and `bin/codex-shim` launcher."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from mypai.cli import codex_shim

REPO_ROOT = Path(__file__).resolve().parents[2]
CODEX_SHIM_BIN = REPO_ROOT / "bin" / "codex-shim"


def _write_fake_omp(bin_dir: Path, script_body: str) -> Path:
    omp_path = bin_dir / "omp"
    omp_path.write_text(script_body, encoding="utf-8")
    omp_path.chmod(0o755)
    return omp_path


def test_codex_shim_help_version_and_non_exec_rejected() -> None:
    h = subprocess.run(
        [sys.executable, str(CODEX_SHIM_BIN), "--help"], capture_output=True, text=True
    )
    assert h.returncode == 0
    assert "codex-shim" in h.stdout
    assert "codex exec" in h.stdout

    v = subprocess.run(
        [sys.executable, str(CODEX_SHIM_BIN), "--version"], capture_output=True, text=True
    )
    assert v.returncode == 0
    assert "(codex-shim omp backend)" in v.stdout

    bad = subprocess.run(
        [sys.executable, str(CODEX_SHIM_BIN), "login"], capture_output=True, text=True
    )
    assert bad.returncode == 2
    assert "only supports 'codex exec" in bad.stderr


def test_codex_shim_model_and_effort_mapping() -> None:
    env = {"LIFEOS_TOOLS_MODEL_NAME": "llama.cpp/qwen3.8-flash-next"}
    assert codex_shim.resolve_model("gpt-5.4", env) == "llama.cpp/qwen3.8-flash-next"
    assert codex_shim.resolve_model("openai/gpt-5.4", env) == "llama.cpp/qwen3.8-flash-next"
    assert codex_shim.resolve_model("CROSS_VENDOR.openai", env) == "llama.cpp/qwen3.8-flash-next"
    assert (
        codex_shim.resolve_model("CROSS_VENDOR.openai/gpt-5", env) == "llama.cpp/qwen3.8-flash-next"
    )
    assert codex_shim.resolve_model("llama.cpp/qwen3.6-35B-A3B", env) == "llama.cpp/qwen3.6-35B-A3B"

    cfg = codex_shim.parse_args(
        [
            "exec",
            "--model",
            "gpt-5.4",
            "-c",
            "model_reasoning_effort=xhigh",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--ephemeral",
            "--cd",
            "/tmp",
            "-o",
            "/tmp/final.txt",
            "-i",
            "/tmp/a.png",
            "-i",
            "/tmp/b.jpg",
            "-",
        ]
    )
    assert cfg.subcommand == "exec"
    assert cfg.cli_model == "gpt-5.4"
    assert cfg.cli_effort == "xhigh"
    assert cfg.cwd == "/tmp"
    assert cfg.output_file == "/tmp/final.txt"
    assert cfg.images == ["/tmp/a.png", "/tmp/b.jpg"]
    assert cfg.prompt_from_stdin is True
    assert codex_shim.resolve_effort(cfg.cli_effort, {}) == "xhigh"
    assert codex_shim.resolve_effort(cfg.cli_effort, {"LIFEOS_TOOLS_MODEL_EFFORT": "low"}) == "low"


def test_codex_shim_exec_end_to_end_with_images_final_file_and_telemetry(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    img1 = tmp_path / "img1.png"
    img1.write_bytes(b"\x89PNG\r\n\x1a\n1")
    img2 = tmp_path / "img2.png"
    img2.write_bytes(b"\x89PNG\r\n\x1a\n2")
    final_file = tmp_path / "out" / "final.txt"
    capture_file = tmp_path / "captured.json"

    _write_fake_omp(
        bin_dir,
        f"""#!/usr/bin/env python3
import json, os, pathlib, sys
pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{
    "args": sys.argv[1:],
    "stdin": sys.stdin.read(),
    "cwd": os.getcwd(),
    "router_client_id": os.environ.get("MYPAI_ROUTER_CLIENT_ID"),
    "parent_call_id": os.environ.get("MYPAI_PARENT_CALL_ID"),
    "openai_key": os.environ.get("OPENAI_API_KEY"),
    "ephemeral": os.environ.get("OMP_EPHEMERAL"),
    "agy_ephemeral": os.environ.get("AGY_EPHEMERAL"),
}}))
print(json.dumps({{
    "type": "message_end",
    "message": {{
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "qwen3.8-flash-next",
        "content": [{{"type": "text", "text": "VERDICT_OK"}}],
        "usage": {{"input": 80, "cacheRead": 20, "cacheWrite": 0, "output": 12}},
        "stopReason": "stop",
    }},
}}))
""",
    )

    telemetry_posts: list[dict[str, Any]] = []

    class _TelHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            telemetry_posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _TelHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        env = os.environ.copy()
        env.pop("MYPAI_TELEMETRY_DISABLE", None)
        env["XDG_DATA_HOME"] = str(tmp_path / "xdg-data")
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["PI_OMP_PATH"] = str(bin_dir / "omp")
        env["LIFEOS_TOOLS_MODEL_NAME"] = "llama.cpp/qwen3.8-flash-next"
        env["OPENAI_API_KEY"] = "sk-should-be-stripped"
        env["PRINCIPAL_GATEWAY_URL"] = f"http://127.0.0.1:{port}"
        env["MYPAI_GATEWAY_TOKEN"] = "gw-secret"
        env["MYPAI_PARENT_CALL_ID"] = "CL-upstream-root"

        res = subprocess.run(
            [
                sys.executable,
                str(CODEX_SHIM_BIN),
                "exec",
                "--model",
                "CROSS_VENDOR.openai",
                "-c",
                "model_reasoning_effort=high",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ephemeral",
                "--cd",
                str(work_dir),
                "-o",
                str(final_file),
                "-i",
                str(img1),
                "-i",
                str(img2),
                "--source",
                "lifeos:review",
                "-",
            ],
            input="Inspect both screenshots.",
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "VERDICT_OK"
        assert final_file.read_text(encoding="utf-8") == "VERDICT_OK"

        captured = json.loads(capture_file.read_text(encoding="utf-8"))
        args = captured["args"]
        for expected in (
            "-p",
            "--no-session",
            "--no-skills",
            "--no-rules",
            "--no-title",
            "--no-judge",
            "--no-spotlight",
            "--only-mcp=mypai",
            "--no-extensions",
            "--no-context-files",
            "--profile=isolated",
            "--mode=json",
            "--model=llama.cpp/qwen3.8-flash-next",
            "--thinking=medium",
            "--no-tools",
        ):
            assert expected in args, f"Missing {expected} in {args}"
        assert f"@{img1.resolve()}" in args
        assert f"@{img2.resolve()}" in args
        assert captured["stdin"] == "Inspect both screenshots."
        assert captured["cwd"] == str(work_dir)
        assert captured["router_client_id"] == "lifeos"
        assert captured["openai_key"] is None
        assert captured["ephemeral"] == "1"
        assert captured["agy_ephemeral"] == "1"
        assert captured["parent_call_id"].startswith("CL-")

        done_rows = [p for p in telemetry_posts if p.get("status") == "done"]
        assert len(done_rows) == 1
        row = done_rows[0]
        assert row["runner"] == "codex-shim"
        assert row["lane"] == "local"
        assert row["client_id"] == "lifeos"
        assert row["source"] == "lifeos:review"
        assert row["parent_call_id"] == "CL-upstream-root"
        assert row["call_id"] == captured["parent_call_id"]
        assert row["input_tokens"] == 80
        assert row["cached_input_tokens"] == 20
        assert row["output_tokens"] == 12
    finally:
        server.shutdown()
        server.server_close()


def test_codex_shim_missing_image_fails_closed(tmp_path: Path) -> None:
    res = subprocess.run(
        [
            sys.executable,
            str(CODEX_SHIM_BIN),
            "exec",
            "--model",
            "gpt-5.4",
            "-i",
            str(tmp_path / "does-not-exist.png"),
            "-",
        ],
        input="hi",
        capture_output=True,
        text=True,
    )
    assert res.returncode == 1
    assert "Image file not found" in res.stderr
