#!/usr/bin/env python3
"""Draw the evaluation sample from the reproduced instances.

Eligible: provider-facing (read from the diff, see classify.py), merged on or after --since, with a
test that ran and failed at base and a package that is fully green with the fix. At most --per-repo
from one repository, so that no code base dominates.

Usage: sample.py <merge-log-data> <results/pool.jsonl> <out.json> [--n 100] [--since 2026-12-01]
"""
import argparse
import collections
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import classify  # noqa: E402
import run_pool  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("root"), ap.add_argument("pool"), ap.add_argument("out")
ap.add_argument("--n", type=int, default=100)
ap.add_argument("--since", default="2026-12-01")
ap.add_argument("--per-repo", type=int, default=3)
ap.add_argument("--seed", type=int, default=20261222)
a = ap.parse_args()

eligible = []
for (repo, number), r in run_pool.read_jsonl(a.pool).items():
    if r["outcome"] != "REPRODUCED" or r.get("fail_kind") != "assertion" or not r.get("all_pass_after"):
        continue
    fx = classify.load(a.root, repo, number)
    if not fx or (fx.get("merged_at") or "") < a.since or not r.get("resolved_by", "").startswith(("recorded", "upstream")):
        continue
    category = classify.classify(fx)[0]
    if category in (classify.NOT_PROVIDER, "Documentation"):
        continue
    eligible.append(dict(repo=repo, number=number, base=r["base"], lang=r["runner_lang"], category=category,
                         merged_at=fx["merged_at"], fail_to_pass=r["fail_to_pass"], tests_run=r["tests_run"]))
eligible.sort(key=lambda r: (r["repo"], r["number"]))
random.Random(a.seed).shuffle(eligible)
seen, picked = collections.Counter(), []
for r in eligible:
    if seen[r["repo"]] < a.per_repo and len(picked) < a.n:
        seen[r["repo"]] += 1
        picked.append(r)
json.dump(sorted(picked, key=lambda r: (r["repo"], r["number"])), open(a.out, "w"), indent=1)
print(f"{len(eligible)} eligible, {len(picked)} picked from {len(seen)} repositories")
print("language:", dict(collections.Counter(r["lang"] for r in picked).most_common()))
print("category:", dict(collections.Counter(r["category"] for r in picked).most_common()))
