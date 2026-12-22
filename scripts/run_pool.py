#!/usr/bin/env python3
"""Run the reproduction harness over a pool of instances: parallel, resumable, disk-aware.

  - resumable: every finished instance is appended to the results file at once, and a restart
    skips any instance that already has an outcome there or in a --known file.
  - sharded: `--shard i/n` takes the i-th of n parts. A repository stays in one part when it
    can, so its dependencies are downloaded once.
  - bounded: `--deadline-min` stops starting instances in time to save what is done.
  - disk-aware: before an instance starts, if free space is below a floor the shared caches are
    cleared. That costs re-downloads, which is better than a run that dies at 99%.

Usage:
  run_pool.py <merge-log-data> <scored.json> <workdir> <results.jsonl> [options]
    --langs Go,Python          repository languages to include (default: all)
    --repos a/b,c/d            only these repositories
    --known FILE               results file whose instances are not run again
    --redo OUTCOME,...         ...except those with one of these outcomes
    --only FILE                run just the instances in this JSON list ({repo, number} each)
    --limit N                  at most N instances, chosen at random (seeded)
    --shard I/N                part I (from 1) of N
    --workers W                parallel instances (default 3)
    --deadline-min M           start nothing after M minutes
    --min-free-gb G            clear caches when free disk falls under G (default 10)
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reproduce  # noqa: E402
import runners  # noqa: E402

TOOLS = {"go": ["go", "version"], "uv": ["uv", "--version"], "node": ["node", "--version"],
         "pnpm": ["pnpm", "--version"], "bun": ["bun", "--version"], "python": ["python3", "--version"],
         "gcc": ["gcc", "--version"], "cargo": ["cargo", "--version"], "ruby": ["ruby", "--version"],
         "dotnet": ["dotnet", "--version"], "java": ["java", "--version"], "mvn": ["mvn", "--version"],
         "php": ["php", "--version"], "elixir": ["elixir", "--short-version"]}


def toolchain() -> dict:
    """The tool versions in effect, saved beside the results: a result is only interpretable with
    them, since they change what installs and runs."""
    out = {}
    for name, cmd in TOOLS.items():
        try:
            out[name] = subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.splitlines()[0]
        except (OSError, IndexError, subprocess.TimeoutExpired):
            out[name] = None
    return dict(out, os=platform.platform(), cpus=os.cpu_count(), harness=reproduce.HARNESS)


def read_jsonl(path):
    """The last record per instance."""
    latest = {}
    if path and os.path.exists(path):
        for line in open(path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            latest[(r["repo"], r["number"])] = r
    return latest


def caches_for(workdir):
    root = os.path.join(os.path.abspath(workdir), "_cache")
    sub = {"Go": "gomod", "Python": "uv", "TypeScript": "npm", "Rust": "cargo", "Ruby": "bundle",
           "C#": "nuget", "Java": "jvm", "Kotlin": "jvm", "PHP": "composer", "Elixir": "mix"}
    out = {k: os.path.join(root, sub[k]) for k in runners.CACHE_KEYS}
    for p in out.values():
        os.makedirs(p, exist_ok=True)
    return out, root


def shard(rows, i, n):
    """Part i of n: repositories dealt from the largest to the currently lightest part. A
    repository bigger than a fair part is split."""
    fair = max(4, -(-len(rows) // n))
    groups = collections.defaultdict(list)
    for r in rows:
        groups[r["repo"]].append(r)
    chunks = []
    for g in groups.values():
        chunks += [g[k:k + fair] for k in range(0, len(g), fair)]
    parts = [[] for _ in range(n)]
    for c in sorted(chunks, key=lambda c: (-len(c), c[0]["repo"], c[0]["number"])):
        min(parts, key=len).extend(c)
    return parts[i - 1]


def select(a):
    rows = [r for r in json.load(open(a.scored)) if r["verdict"] in ("candidate", "maybe")]
    if a.langs:
        rows = [r for r in rows if r["lang"] in a.langs.split(",")]
    if a.repos:
        rows = [r for r in rows if r["repo"] in a.repos.split(",")]
    if a.only:
        wanted = {(r["repo"], r["number"]) for r in json.load(open(a.only))}
        rows = [r for r in rows if (r["repo"], r["number"]) in wanted]
    redo = set(a.redo.split(",")) if a.redo else set()
    known = {k for k, r in read_jsonl(a.known).items() if r["outcome"] not in redo}
    rows = sorted((r for r in rows if (r["repo"], r["number"]) not in known),
                  key=lambda r: (r["repo"], r["number"]))
    if a.limit and len(rows) > a.limit:
        rows = random.Random(a.seed).sample(rows, a.limit)
    if a.shard:
        i, n = map(int, a.shard.split("/"))
        rows = shard(rows, i, n)
    done = read_jsonl(a.results)
    return [r for r in rows if (r["repo"], r["number"]) not in done]


def work(args):
    root, inst, workdir, caches = args
    inst_dir = os.path.join(workdir, f"w{os.getpid()}")
    os.makedirs(inst_dir, exist_ok=True)
    return reproduce.one(inst, root, inst_dir, caches)


def main() -> int:
    ap = argparse.ArgumentParser()
    for name in ("root", "scored", "workdir", "results"):
        ap.add_argument(name)
    for name in ("--langs", "--repos", "--known", "--redo", "--only", "--shard"):
        ap.add_argument(name, default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--deadline-min", type=float, default=0)
    ap.add_argument("--min-free-gb", type=float, default=10.0)
    a = ap.parse_args()

    todo = select(a)
    print(f"{len(todo)} instances to run with {a.workers} workers", flush=True)
    for lang, n in collections.Counter(r["lang"] for r in todo).most_common():
        print(f"   {lang:<11} {n:>4}", flush=True)
    os.makedirs(a.workdir, exist_ok=True)
    with open(a.results + ".toolchain.json", "w") as f:
        json.dump(dict(started=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **toolchain()), f, indent=1)
    if not todo:
        open(a.results, "a").close()
        return 0
    caches, cache_root = caches_for(a.workdir)

    t0, n_done, tally, queue = time.time(), 0, collections.Counter(), list(todo)
    late = lambda: a.deadline_min and time.time() - t0 > a.deadline_min * 60
    free = lambda: shutil.disk_usage(a.workdir).free / 1e9
    with cf.ProcessPoolExecutor(max_workers=a.workers) as pool, open(a.results, "a") as out:
        pending = {}

        def submit_more():
            while queue and len(pending) < a.workers and not late():
                if free() < a.min_free_gb:
                    if pending:
                        return
                    subprocess.run(["chmod", "-R", "u+w", cache_root], check=False)
                    shutil.rmtree(cache_root, ignore_errors=True)
                    for p in caches.values():
                        os.makedirs(p, exist_ok=True)
                    print(f"   [disk] under {a.min_free_gb} GB free, caches cleared", flush=True)
                inst = queue.pop(0)
                pending[pool.submit(work, (a.root, inst, a.workdir, caches))] = inst

        submit_more()
        while pending:
            finished, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for fut in finished:
                inst = pending.pop(fut)
                try:
                    rec = fut.result()
                except Exception as exc:
                    rec = dict(repo=inst["repo"], number=inst["number"], lang=inst["lang"], outcome="ERROR",
                               detail=f"{type(exc).__name__}: {exc}", harness=reproduce.HARNESS, seconds=0)
                out.write(json.dumps(rec) + "\n")
                out.flush()
                n_done += 1
                tally[rec["outcome"]] += 1
                print(f"[{n_done}/{len(todo)}] {rec.get('runner_lang') or rec['lang']:<10} {rec['outcome']:<22} "
                      f"{rec['repo']}#{rec['number']}  {rec['seconds']:.0f}s  ({free():.0f} GB free)"
                      + ("" if rec["outcome"] == "REPRODUCED" else "  " + rec["detail"].replace("\n", " ")[-160:]),
                      flush=True)
            submit_more()
    if queue:
        print(f"deadline reached: {len(queue)} instances left for the next run")
    print("outcomes:", dict(tally.most_common()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
