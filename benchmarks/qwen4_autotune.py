#!/usr/bin/env python3
"""Auto-tuner for Qwen4-35B-A3B llama.cpp settings on the Z6 (method from the
"Self-Tuning AI Agent" video: sweep --n-cpu-moe downward, then the GPU expert-cache,
thread count and MTP draft depth; stop when gains stall).

Runs llama-bench INSIDE the GPU-enabled llama.cpp docker image on the Z6, so no
host-side build is needed. Designed to run on the Z6 host (TrueNAS) with the model
at /mnt/NVME/APPS/qwen4/.

Usage (on the Z6):
  python3 qwen4_autotune.py                # full sweep
  python3 qwen4_autotune.py --quick        # n-cpu-moe sweep only
  python3 qwen4_autotune.py --resume       # skip sweeps with a saved result file

Output: qwen4_tune_results.json + a compose-ready llama-server command.
Write the winning flags into NVME/APPS/qwen4/compose.yml after review.
"""
import argparse
import json
import os
import subprocess
import time

IMAGE = os.environ.get("LLAMA_IMAGE", "ghcr.io/ggml-org/llama.cpp:full-cuda")
MODEL_DIR = os.environ.get("QWEN4_DIR", "/mnt/NVME/APPS/qwen4")
MODEL = os.path.join(MODEL_DIR, "UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf")
LAYERS = 40  # Qwen4-35B-A3B layer count
RESULTS = os.path.join(MODEL_DIR, "tune_results.json")

results = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "runs": []}


def bench(extra_flags, label, threads=16, quick=True):
    """Run llama-bench once with the given extra flags; return (gen tok/s, prefill tok/s)."""
    cmd = ["docker", "run", "--rm", "--gpus", "all",
           "--entrypoint", "/app/llama-bench",
           "-v", f"{MODEL_DIR}:/models:ro", IMAGE,
           "-m", "/models/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf",
           "-p", "512" if quick else "2048", "-n", "128" if quick else "256",
           "-o", "csv"] + extra_flags
    if "-t" not in extra_flags:
        cmd += ["-t", str(threads)]
    print(f"  [{label}] {' '.join(extra_flags)}")
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800).stdout
    except subprocess.TimeoutExpired:
        print("    TIMEOUT")
        return None, None
    # llama-bench -o csv emits one row per test: prefill rows have n_gen=0,
    # generation rows have n_prompt=0 (or low); speed lives in avg_ts.
    import csv as _csv
    import io as _io
    gen = pre = None
    lines = [l for l in out.splitlines() if l.strip()]
    if len(lines) >= 2:
        rows = list(_csv.DictReader(_io.StringIO("\n".join(lines))))
        for row in rows:
            try:
                n_prompt = int(float(row.get("n_prompt", 0) or 0))
                n_gen = int(float(row.get("n_gen", 0) or 0))
                ts = float(row.get("avg_ts", 0) or 0)
            except ValueError:
                continue
            if n_gen > 0 and ts:
                gen = ts
            elif n_prompt > 0 and ts:
                pre = ts
    rec = {"label": label, "flags": " ".join(extra_flags), "gen_tok_s": gen, "prefill_tok_s": pre,
           "raw": out[-500:]}
    results["runs"].append(rec)
    print(f"    -> {gen} tok/s gen, {pre} tok/s prefill" if gen else "    -> parse failed, see raw")
    return gen, pre


def save():
    with open(RESULTS, "w") as f:
        json.dump(results, f, indent=1)


def sweep_ncmoe(quick=True):
    """Video recipe: start at full layer count, step down by 2, keep best gen speed."""
    best = {"gen": -1}
    n = LAYERS
    stall = 0
    failures = 0
    while n >= 0:
        flags = ["-ngl", "99", "-fa", "on", "--n-cpu-moe", str(n)]
        gen, pre = bench(flags, f"ncmoe{n}", quick=quick)
        if gen is None:
            # likely VRAM exhaustion: crossing below the fit boundary
            failures += 1
            if failures >= 2:
                print(f"  2 consecutive run failures — VRAM boundary crossed at n={n}")
                break
        elif gen > best["gen"]:
            best = {"gen": gen, "pre": pre, "ncmoe": n, "flags": flags}
            failures = 0
        else:
            failures = 0
        n -= 2
    results["best_ncmoe"] = best
    print(f"  BEST n-cpu-moe: {best}")
    save()
    return best


def sweep_cache(best, quick=True):
    """--moe-cache-mib: GPU LRU cache of hot experts. Subject to 8 GB VRAM; keep 1 GB free."""
    base = list(best["flags"]) if best.get("ncmoe", 0) >= 0 else ["-cmoe", "-ngl", "99", "-fa", "on"]
    out_best = best
    for mib in [1024, 2048, 4096, 6144]:
        flags = base + ["--moe-cache-mib", str(mib)]
        gen, pre = bench(flags, f"cache{mib}", quick=quick)
        if gen and gen > out_best["gen"]:
            out_best = {"gen": gen, "pre": pre, "ncmoe": best.get("ncmoe"), "flags": flags}
    results["best_cache"] = out_best
    print(f"  BEST with cache: {out_best}")
    save()
    return out_best


def sweep_threads_and_mtp(best, quick=True):
    out_best = best
    for t in [8, 12, 16]:
        flags = [x for x in best["flags"]] + ["-t", str(t)]
        gen, pre = bench(flags, f"t{t}", quick=quick)
        if gen and gen > out_best["gen"]:
            out_best = {**out_best, "gen": gen, "pre": pre, "flags": flags}
    for draft in [1, 2]:
        flags = [x for x in out_best["flags"]] + ["--spec-type", "draft-mtp", "--spec-draft-n-max", str(draft)]
        gen, pre = bench(flags, f"mtp{draft}", quick=quick)
        if gen and gen > out_best["gen"]:
            out_best = {**out_best, "gen": gen, "pre": pre, "flags": flags}
    results["best_final"] = out_best
    save()
    return out_best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", default=True)
    ap.add_argument("--full", action="store_true")
    ap.add_argument("--resume", action="store_true", help="reuse saved best_ncmoe and run full phases")
    args = ap.parse_args()
    quick = not args.full

    if args.resume and os.path.exists(RESULTS):
        with open(RESULTS) as f:
            saved = json.load(f)
        best = saved.get("best_ncmoe") or {"gen": -1, "flags": ["-ngl", "99", "-fa", "on", "--n-cpu-moe", "30"]}
        print(f"RESUME: reusing best_ncmoe {best}")
    else:
        best = sweep_ncmoe(quick=quick)
    if not args.quick or args.full or args.resume:
        best = sweep_cache(best, quick=quick)
        best = sweep_threads_and_mtp(best, quick=quick)

    flags_list = list(best.get("flags") or [])  # type: ignore[arg-type]
    server_cmd = ("llama-server -m /models/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf "
                  "--jinja -c 32768 --host 0.0.0.0 " + " ".join(str(f) for f in flags_list))
    results["compose_command"] = server_cmd
    save()
    print("\n## Winning configuration\n")
    print(f"gen {best['gen']} tok/s / prefill {best.get('pre')} tok/s")
    print(server_cmd)


if __name__ == "__main__":
    main()
