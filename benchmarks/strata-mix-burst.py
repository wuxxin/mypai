#!/usr/bin/env python3
"""Session-6-compatible mixed burst for the Round 7 parallel cells.

Request shape (aggregate throughput target, not latency):
  1 x 53,900-token "omp" prompt      -> 1,600 out
  2 x  8,000-token "side" prompts    ->   100 out each
  4 x  1,000-token "lifeos" prompts  ->    52 out each
Total 2,008 output tokens, matching S6-MIX-p1/p2 ("53.9K omp + 2x8K side + 4x1K lifeos, 2,008 out").

All seven requests are submitted concurrently (threads), so the engine sees a real
multi-stream burst. Reported metrics:
  - agg_out_tok_s : sum(completion_tokens) / wall (first submit -> last finish)
  - wall_s        : burst duration
  - per-stream gen tok/s (solo floor = min over streams; S6 p2 collapse evidence)

Deterministic prompts (seeded), streaming disabled, temperature 0 for reproducibility.
"""

import argparse
import json
import random
import sys
import threading
import time
import urllib.request

VOCAB = [
    "alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta", "iota", "kappa",
    "lambda", "mu", "nu", "xi", "omicron", "pi", "rho", "sigma", "tau", "upsilon",
]

# (name, prompt_words, max_tokens, seed)
REQUESTS = [
    ("omp", 53900, 1600, 11),
    ("side0", 8000, 100, 21),
    ("side1", 8000, 100, 22),
    ("lifeos0", 1000, 52, 31),
    ("lifeos1", 1000, 52, 32),
    ("lifeos2", 1000, 52, 33),
    ("lifeos3", 1000, 52, 34),
]


def make_prompt(words: int, seed: int) -> str:
    rnd = random.Random(seed)
    return " ".join(rnd.choice(VOCAB) for _ in range(words))


def one_request(base_url: str, name: str, words: int, max_tokens: int, seed: int, out: dict) -> None:
    body = json.dumps(
        {
            "model": "qwen3.8-flash-next",
            "max_tokens": max_tokens,
            "temperature": 0,
            "messages": [{"role": "user", "content": make_prompt(words, seed)}],
        }
    ).encode()
    req = urllib.request.Request(
        f"{base_url}/chat/completions", data=body, headers={"content-type": "application/json"}
    )
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=900) as resp:
            payload = json.loads(resp.read())
        dt = time.monotonic() - t0
        usage = payload.get("usage") or {}
        comp = int(usage.get("completion_tokens") or 0)
        out[name] = {
            "ok": True,
            "wall_s": round(dt, 2),
            "completion_tokens": comp,
            "gen_tok_s": round(comp / dt, 1) if dt > 0 else 0.0,
            "finish": (payload.get("choices") or [{}])[0].get("finish_reason"),
        }
    except Exception as exc:  # noqa: BLE001 - report, don't kill the burst
        out[name] = {"ok": False, "error": str(exc)[:200], "wall_s": round(time.monotonic() - t0, 2)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:20080/v1")
    ap.add_argument("--out", default="")
    ap.add_argument(
        "--seed-offset",
        type=int,
        default=0,
        help="added to every prompt seed; vary per cell to defeat the prompt cache (cold-prefill comparability)",
    )
    args = ap.parse_args()

    requests = [(n, w, m, s + args.seed_offset) for n, w, m, s in REQUESTS]
    results: dict = {}
    threads = [
        threading.Thread(target=one_request, args=(args.base_url, n, w, m, s, results), daemon=True)
        for n, w, m, s in requests
    ]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.monotonic() - t0

    total_out = sum(r.get("completion_tokens", 0) for r in results.values() if r.get("ok"))
    gens = [r["gen_tok_s"] for r in results.values() if r.get("ok") and r["completion_tokens"]]
    summary = {
        "wall_s": round(wall, 2),
        "total_out_tokens": total_out,
        "agg_out_tok_s": round(total_out / wall, 2) if wall > 0 else 0.0,
        "solo_floor_tok_s": min(gens) if gens else 0.0,
        "streams_ok": len(gens),
        "streams_failed": len(REQUESTS) - len(gens),
        "per_stream": results,
    }
    print(json.dumps(summary, indent=1))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=1)
    return 0 if summary["streams_failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
