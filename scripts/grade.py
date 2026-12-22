#!/usr/bin/env python3
"""Score model patches: does each one make the failing tests pass without breaking others?

For every instance the grader first repeats the reference check (base fails, the merged fix
passes) in the same environment, and only then applies each patch. If the reference does not hold
there, the instance is reported as ungradeable instead of counting against a model.

A patch is `resolved` when every fail_to_pass test passes and no test that passed at base fails.

Usage: grade.py <merge-log-data> <sample.json> <workdir> <out.jsonl> <predictions.jsonl>... [--shard I/N]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reproduce  # noqa: E402
import run_pool  # noqa: E402


def grade(args):
    root, inst, patches, workdir, caches = args
    out, it, rec = [], None, {}
    t0 = time.time()
    base = dict(repo=inst["repo"], number=inst["number"])
    try:
        d = os.path.join(workdir, f"w{os.getpid()}")
        os.makedirs(d, exist_ok=True)
        it = reproduce.Instance(inst, root, d, caches, rec)
        it.setup()
        before = it.test("base")
        it.code()
        reference = it.test("reference")
        wanted = set(reproduce.verdict(rec, before, reference))
        if not it.code(forward=False):
            raise reproduce.Stop("APPLY_FAIL", "the reference could not be reverted")
        for model, patch in patches.items():
            r = dict(base, model=model, status="no_patch", resolved=False)
            if patch.strip():
                ok, err = reproduce.apply_patch(it.dest, patch, "model")
                if not ok:
                    r.update(status="does_not_apply", detail=err[-200:])
                else:
                    try:
                        after = it.test("model patch")
                        now = after["tests"]
                        missing = sorted(t for t in wanted if now.get(t) != "pass")
                        # a test the reference also breaks or loses is not held against the patch
                        broken = sorted(t for t, v in before["tests"].items() if v == "pass"
                                        and now.get(t) != "pass" and reference["tests"].get(t) == "pass")
                        r.update(resolved=not missing and not broken,
                                 status="resolved" if not missing and not broken else
                                 "still_failing" if missing else "breaks_tests",
                                 wanted=len(wanted), missing=len(missing), broken=len(broken))
                        if missing or broken:
                            r["detail"] = after["why"][-200:]
                    except reproduce.Stop as s:
                        r.update(status="timeout", detail=s.args[1])
                    if not reproduce.revert_patch(it.dest, patch, "model")[0]:
                        out.append(r)
                        raise reproduce.Stop("APPLY_FAIL", f"the patch of {model} could not be reverted")
            out.append(r)
    except reproduce.Stop as s:
        done = {r["model"] for r in out}
        out += [dict(base, model=m, status="ungradeable", resolved=None, detail=f"{s.args[0]}: {s.args[1]}"[-200:])
                for m in patches if m not in done]
    finally:
        if it:
            it.close()
    print(f"{inst['repo']}#{inst['number']}  {time.time() - t0:.0f}s  "
          + "  ".join(f"{r['model']}={r['status']}" for r in out), flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root"), ap.add_argument("sample"), ap.add_argument("workdir"), ap.add_argument("out")
    ap.add_argument("predictions", nargs="+")
    ap.add_argument("--shard", default="1/1"), ap.add_argument("--workers", type=int, default=3)
    a = ap.parse_args()
    patches = {}
    for path in a.predictions:
        for line in open(path):
            r = json.loads(line)
            if not r["error"]:
                patches.setdefault((r["repo"], r["number"]), {})[r["model"]] = r["patch"]
    i, n = map(int, a.shard.split("/"))
    sample = [s for s in json.load(open(a.sample)) if (s["repo"], s["number"]) in patches][i - 1::n]
    os.makedirs(a.workdir, exist_ok=True)
    caches, _ = run_pool.caches_for(a.workdir)
    with cf.ProcessPoolExecutor(a.workers) as pool, open(a.out, "w") as out:
        jobs = [(a.root, s, patches[(s["repo"], s["number"])], a.workdir, caches) for s in sample]
        for rows in pool.map(grade, jobs):
            for r in rows:
                out.write(json.dumps(r) + "\n")
            out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
