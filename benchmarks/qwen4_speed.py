#!/usr/bin/env python3
"""Benchmark + test suite for the Qwen4-35B-A3B llama-server backend (local-qwen4).

Two layers:
  1. RAW  — direct against the mini's llama-server (true server speed, no gateway).
  2. GATE — through LiteLLM on Docker01 (routing, served_by, context fallback).

Usage:
  python3 benchmarks/qwen4_speed.py [--skip-quality]

Results print as a markdown table and are written to benchmarks/qwen4_results.json.
API keys are read from env/local key files only; never printed.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request
import urllib.error

RAW_URL = os.environ.get("QWEN4_RAW_URL", "http://127.0.0.1:51599")
GATE_URL = os.environ.get("QWEN4_GATE_URL", "http://172.20.142.7:4000/v1")
MODEL = os.environ.get("QWEN4_MODEL", "unsloth/Qwen4-35B-A3B-GGUF")
ALIAS = "local-qwen4"
KEY_FILE = os.path.expanduser("~/.unsloth/studio/auth/llama_api_key_fe87d8e0a7d85b1b")
RESULTS = os.path.join(os.path.dirname(__file__), "qwen4_results.json")

results = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "raw": {}, "gate": {}, "quality": {}}


def get_raw_key():
    return open(KEY_FILE).read().strip()


def get_gate_key():
    out = subprocess.run(
        ["ssh", "vaxel-docker", "cd /opt/stacks/ember && grep '^LITELLM_MASTER_KEY=' .env | cut -d= -f2-"],
        capture_output=True, text=True).stdout.strip()
    assert len(out) > 20, "could not fetch LITELLM master key"
    return out


def chat(base_url, key, model, messages, max_tokens=200, timeout=600, expect_ok=True):
    body = json.dumps({"model": model, "messages": messages, "max_tokens": max_tokens}).encode()
    req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body,
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        d = json.load(resp)
        wall = time.time() - t0
        t = d.get("timings", {})
        msg = d["choices"][0]["message"]
        out = {
            "ok": True, "status": resp.status, "wall_s": round(wall, 2),
            "served_model": d.get("model"),
            "prompt_n": t.get("prompt_n"),
            "prefill_tok_s": round(1000 / t["prompt_per_token_ms"], 1) if t.get("prompt_per_token_ms") else None,
            "gen_tok_s": round(1000 / t["predicted_per_token_ms"], 1) if t.get("predicted_per_token_ms") else None,
            "gen_tokens": t.get("predicted_n"),
            "content": msg.get("content"),
            "reasoning_tokens_est": len((msg.get("reasoning_content") or "").split()),
            "finish": d["choices"][0].get("finish_reason"),
        }
        return out
    except urllib.error.HTTPError as e:
        err = e.read().decode(errors="replace")[:400]
        return {"ok": False, "status": e.code, "wall_s": round(time.time() - t0, 2), "error": err, "content": None}


_SENTENCES = [
    "The homelab network uses VLAN segmentation across three subnets.",
    "ZFS snapshots replicate nightly to the offsite backup target.",
    "Container workloads are orchestrated through a compose-based stack.",
    "Observability relies on scraped metrics and structured log shipping.",
    "Access control is enforced at the reverse proxy with signed sessions.",
    "The storage tier separates fast NVMe pools from durable spinning rust.",
    "Automated runs reconcile desired state with the deployed services.",
    "Certificate rotation happens through the DNS challenge workflow.",
]

def filler(reps):
    """Non-repeating filler: cycles distinct sentences (~13 tokens each)."""
    return " ".join(_SENTENCES[i % len(_SENTENCES)] for i in range(reps))


# ---------------- RAW: generation speed ----------------
def bench_gen_speed(key, runs=3):
    rows = []
    for i in range(runs):
        r = chat(RAW_URL + "/v1", key, MODEL,
                 [{"role": "user", "content": "Write a detailed 300-word explanation of how a bicycle drivetrain works."}],
                 max_tokens=400)
        rows.append(r)
        print(f"  gen run {i+1}: {r['gen_tok_s']} tok/s, {r['gen_tokens']} tok, wall {r['wall_s']}s")
    good = [r["gen_tok_s"] for r in rows if r["ok"] and r["gen_tok_s"]]
    results["raw"]["gen_speed"] = {
        "runs": rows,
        "median_tok_s": round(statistics.median(good), 1) if good else None,
        "spread": [min(good), max(good)] if good else None,
    }


# ---------------- RAW: prefill scaling ----------------
def bench_prefill(key):
    out = []
    for reps, label in [(80, "~1k tok"), (200, "~2.5k tok"), (420, "~5k tok")]:
        r = chat(RAW_URL + "/v1", key, MODEL,
                 [{"role": "user", "content": "Summarise the document in one sentence.\n\n" + filler(reps)}],
                 max_tokens=80)
        out.append({"label": label, "prompt_n": r.get("prompt_n"), "prefill_tok_s": r.get("prefill_tok_s"),
                    "wall_s": r.get("wall_s"), "ok": r["ok"], "error_head": (r.get("error") or "")[:200]})
        print(f"  prefill {label}: {r.get('prefill_tok_s')} tok/s (prompt_n={r.get('prompt_n')})")
    results["raw"]["prefill_scaling"] = out


# ---------------- RAW: context ceiling ----------------
def bench_context(key):
    # Studio launched with -c 8192. Probe just above it with a long prompt.
    r = chat(RAW_URL + "/v1", key, MODEL,
             [{"role": "user", "content": filler(1800) + "\nReply with OK."}], max_tokens=20, timeout=300)
    results["raw"]["context_ceiling"] = {
        "prompt_n": r.get("prompt_n"), "status": r.get("status"), "ok_flag": r["ok"],
        "error_head": (r.get("error") or "")[:200], "note": "Studio launched with -c 8192",
    }
    print(f"  >8k prompt: status={r.get('status')} ok={r['ok']} err={r.get('error','')[:80]}")


# ---------------- GATE: routing + fallback ----------------
def bench_gate():
    key = get_gate_key()
    # 1. alias routes to the right backend
    r = chat(GATE_URL, key, ALIAS, [{"role": "user", "content": "Reply with exactly: routed"}], max_tokens=300)
    routed = r["ok"] and r.get("served_model") == MODEL
    results["gate"]["routing"] = {"alias": ALIAS, "served_model": r.get("served_model"),
                                  "expected": MODEL, "pass": routed, "probe": r}
    print(f"  routing local-qwen4 -> {r.get('served_model')}: {'PASS' if routed else 'FAIL'}")
    # 2. context-window fallback: 12k-token prompt must escalate to cloud-glm
    long_msgs = [{"role": "user", "content": filler(3000) + "\nReply with OK."}]
    r2 = chat(GATE_URL, key, ALIAS, long_msgs, max_tokens=20, timeout=600)
    served = r2.get("served_model", "")
    fallback_ok = r2["ok"] and ("glm" in served.lower() or "openrouter" in served.lower())
    results["gate"]["context_fallback"] = {"served_model": served, "pass": fallback_ok, "probe": {k: r2[k] for k in ("ok", "status", "wall_s")}}
    print(f"  context fallback served {served}: {'PASS' if fallback_ok else 'FAIL'}")


# ---------------- QUALITY sanity ----------------
def quality_checks(key):
    checks = []
    def add(name, resp, ok, detail):
        checks.append({"name": name, "pass": ok, "detail": detail, "gen_tok_s": resp.get("gen_tok_s")})
        print(f"  {name}: {'PASS' if ok else 'FAIL'} ({detail})")

    r = chat(RAW_URL + "/v1", key, MODEL,
             [{"role": "user", "content": "What is 17 * 23? Answer with just the number."}], max_tokens=1500)
    content = (r.get("content") or "").strip()
    add("math_391", r, "391" in content, content[:60])

    r = chat(RAW_URL + "/v1", key, MODEL,
             [{"role": "user", "content": "Return ONLY a JSON object with key 'city' set to 'York'. No other text."}],
             max_tokens=1500)
    content = (r.get("content") or "").strip()
    try:
        json.loads(content)
        ok = True
    except Exception:
        ok = False
    add("json_strict", r, ok, content[:80])

    r = chat(RAW_URL + "/v1", key, MODEL,
             [{"role": "user", "content": "In one sentence: what does 'idempotent' mean for an HTTP PUT?"}], max_tokens=800)
    content = (r.get("content") or "").lower()
    add("concept_put_idempotent", r, ("same" in content or "repeat" in content) and "put" in content, (r.get("content") or "")[:80])

    # agentic-style: tool-call JSON with a system prompt (Hermes-like shape)
    r = chat(RAW_URL + "/v1", key, MODEL,
             [{"role": "system", "content": "You are an agent. When asked to act, emit a JSON object {\"tool\": name, \"args\": {...}} and nothing else."},
              {"role": "user", "content": "Check the weather in Leeds."}], max_tokens=800)
    content = (r.get("content") or "")
    add("agent_tool_json", r, '"tool"' in content or "'tool'" in content, content[:80])

    results["quality"]["checks"] = checks
    results["quality"]["reasoning_note"] = "server launched with --reasoning on; reasoning tokens count against max_tokens"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-quality", action="store_true")
    args = ap.parse_args()
    key = get_raw_key()

    print("RAW: generation speed")
    bench_gen_speed(key)
    print("RAW: prefill scaling")
    bench_prefill(key)
    print("RAW: context ceiling")
    bench_context(key)
    print("GATE: routing + fallback via LiteLLM")
    bench_gate()
    if not args.skip_quality:
        print("QUALITY sanity checks")
        quality_checks(key)

    with open(RESULTS, "w") as f:
        json.dump(results, f, indent=1)
    print(f"\nSaved -> {RESULTS}")

    # summary table
    g = results["raw"]["gen_speed"].get("median_tok_s")
    pre = [(o["label"], o["prefill_tok_s"]) for o in results["raw"].get("prefill_scaling", [])]
    q = sum(1 for c in results["quality"].get("checks", []) if c["pass"])
    qn = len(results["quality"].get("checks", []))
    print("\n## Summary\n")
    print(f"- Generation: median **{g} tok/s** (spread {results['raw']['gen_speed'].get('spread')})")
    for label, ps in pre:
        print(f"- Prefill {label}: **{ps} tok/s**")
    cc = results["raw"].get("context_ceiling", {})
    print(f"- Context probe (>8k): status {cc.get('status')}")
    print(f"- Gate routing: {'PASS' if results['gate']['routing']['pass'] else 'FAIL'}, "
          f"context fallback: {'PASS' if results['gate']['context_fallback']['pass'] else 'FAIL'}")
    if qn:
        print(f"- Quality checks: {q}/{qn} passed")


if __name__ == "__main__":
    main()
