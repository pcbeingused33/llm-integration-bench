#!/usr/bin/env python3
"""How many parts a run needs: prints `total=` and `shards=` (a JSON list of "i/n") for the workflow.

Usage: plan.py <scored.json> <results/pool.jsonl> [--limit N] [--langs ...] [--repos ...] [--redo ...] [--per-shard 95]
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_pool  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("scored"), ap.add_argument("known")
ap.add_argument("--limit", type=int, default=0)
ap.add_argument("--langs", default=""), ap.add_argument("--repos", default=""), ap.add_argument("--redo", default="")
ap.add_argument("--per-shard", type=int, default=95)
a = ap.parse_args()
a.only = a.shard = a.results = ""
a.seed = 7
total = len(run_pool.select(a))
n = min(60, -(-total // a.per_shard))
print(f"total={total}")
print("shards=" + json.dumps([f"{i}/{n}" for i in range(1, n + 1)]))
