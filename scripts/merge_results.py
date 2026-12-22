#!/usr/bin/env python3
"""Fold the result files of a run into the cumulative results, one line per instance.

The shards ran third-party code, so their files are treated as untrusted data: a line is kept only
if it names an instance of the scored pool, only known fields are copied, strings are cut, and
paths are rewritten to placeholders.

Usage: merge_results.py <scored.json> <results/pool.jsonl> <shard.jsonl>...
"""
import json
import os
import re
import sys

OUTCOMES = {"REPRODUCED", "TEST_PASSES_AT_BASE", "STILL_FAILS_AFTER_FIX", "NO_FIX_COMMIT", "SPLIT_FAIL",
            "APPLY_FAIL", "SKIPPED", "RUNNER_ERROR", "FLAKY", "SETUP_FAIL", "NO_RUNNER", "TIMEOUT", "ERROR"}
TEXT = {"detail": 400, "resolved_by": 200, "base": 40, "runner_lang": 20, "runner": 20, "cmd": 600,
        "build": 200, "fail_kind": 20}
NUMBER = {"harness", "seconds", "fail_to_pass_count", "dropped_as_flaky"}
COUNTS = {"ran", "failed", "skipped", "errored"}
PATHS = [(re.compile(r"/[^\s\"']*?/w\d+/[^/\s\"']+-\d+"), "<instance>"),
         (re.compile(r"/[^\s\"']*?/_cache/"), "<cache>/"),
         (re.compile(r"/(?:home|Users)/[^/\s\"']+"), "/home/<user>")]


def text(v, limit):
    v = str(v or "")
    for rx, rep in PATHS:
        v = rx.sub(rep, v)
    v = re.sub(r"\x1b\[[0-9;]*m", "", v)
    return v if len(v) <= limit else "..." + v[-limit:]


def clean(r, row):
    out = dict(repo=row["repo"], number=row["number"], lang=row["lang"], title=row["title"], url=row["url"],
               outcome=r["outcome"])
    out.update({k: text(r[k], n) for k, n in TEXT.items() if r.get(k)})
    out.update({k: r[k] for k in sorted(NUMBER) if isinstance(r.get(k), (int, float))})
    if isinstance(r.get("all_pass_after"), bool):
        out["all_pass_after"] = r["all_pass_after"]
    for k in ("before", "after"):
        if isinstance(r.get(k), dict):
            out[k] = {c: int(r[k].get(c) or 0) for c in sorted(COUNTS)}
    for k, n in (("tests_run", 12), ("fail_to_pass", 50)):
        if isinstance(r.get(k), list):
            out[k] = [text(t, 300) for t in r[k][:n]]
    return out


def main():
    scored, dst, sources = sys.argv[1], sys.argv[2], sys.argv[3:]
    pool = {(r["repo"], r["number"]): r for r in json.load(open(scored))}
    merged, new, refused = {}, 0, 0
    for i, path in enumerate([dst] + sources):
        try:
            lines = open(path, encoding="utf-8", errors="replace").read().split("\n")
        except FileNotFoundError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                key = (r["repo"], r["number"])
                ok = r["outcome"] in OUTCOMES
            except (ValueError, KeyError, TypeError):
                refused += 1
                continue
            if i == 0:
                merged[key] = r
            elif ok and key in pool:
                merged[key] = clean(r, pool[key])
                new += 1
            else:
                refused += 1
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        for key in sorted(merged):
            f.write(json.dumps(merged[key], ensure_ascii=False) + "\n")
    print(f"{new} results folded in, {refused} lines refused, {len(merged)} instances on record")


if __name__ == "__main__":
    main()
