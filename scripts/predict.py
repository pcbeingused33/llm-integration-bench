#!/usr/bin/env python3
"""Ask a Claude model to repair each sampled instance, and record its patch.

The model gets the repository at the base commit with the pull request's tests already in it, and
the names of the tests that fail. It can read, search and edit files of that checkout and nothing
else: no shell, no network, no git history (the fixes are public), no user configuration and no
instruction files from the repository. It cannot run the tests.

Usage: predict.py <merge-log-data> <sample.json> <predictions.jsonl> --model NAME [--workers 3]
Resumable: an instance already predicted for that model is skipped.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import classify  # noqa: E402
import reproduce  # noqa: E402
from runners import run  # noqa: E402

PROMPT = """The repository in the current directory has a bug. The tests that describe the correct \
behaviour are already in place and fail:

{tests}

They are in: {files}

Find the cause in the source code and fix it, so that those tests pass and nothing else breaks. \
Do not edit test files. You can read, search and edit files, but you cannot run anything, so check \
your change by reading. Edit the files directly; when you are done, reply with one sentence that \
says what was wrong."""


def checkout(root, inst, tree, gitdir):
    """The base tree plus the pull request's tests, with its git data kept out of the tree."""
    git = ["git", f"--git-dir={gitdir}", f"--work-tree={tree}"]
    url = f"https://github.com/{inst['repo']}"
    steps = [["git", "init", "-q", "--bare", gitdir],
             ["git", f"--git-dir={gitdir}", "config", "core.bare", "false"],
             git + ["fetch", "-q", "--depth", "1", url, inst["base"]],
             git + ["checkout", "-q", "-f", "FETCH_HEAD"]]
    for s in steps:
        rc, out = run(s, cwd=tree, timeout=1500)  # some repositories are very large
        if rc != 0:
            raise RuntimeError(out[-300:])
    fx = classify.load(root, inst["repo"], inst["number"])
    tests = set(fx["test_files"])
    patch = "".join(reproduce.patch_text(f) for f in fx["files"] if f["filename"] in tests)
    p = os.path.join(gitdir, "tests.patch")
    with open(p, "w") as f:
        f.write(patch)
    rc, out = run(["git", "apply", "--whitespace=nowarn", p], cwd=tree)
    if rc != 0:
        raise RuntimeError("test patch: " + out[-300:])
    run(git + ["add", "-A", "-f"], cwd=tree, timeout=300)
    return git, tests


def ask(model, prompt, tree, budget, limit):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE")}
    cmd = ["claude", "-p", "--model", model, "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
           "--disable-slash-commands", "--no-session-persistence", "--tools", "Read,Grep,Glob,Edit,Write",
           "--permission-mode", "acceptEdits", "--output-format", "json", "--max-budget-usd", str(budget)]
    p = subprocess.run(cmd, input=prompt, cwd=tree, env=env, capture_output=True, text=True, timeout=limit)
    d = json.loads(p.stdout)
    return d[-1] if isinstance(d, list) else d


def predict(args):
    root, inst, model, budget, limit = args
    rec = dict(repo=inst["repo"], number=inst["number"], model=model, patch="", error=None)
    work = tempfile.mkdtemp(prefix="bench-")
    t0 = time.time()
    try:
        tree, gitdir = os.path.join(work, inst["repo"].split("/")[1]), os.path.join(work, "git")
        os.makedirs(tree)
        git, tests = checkout(root, inst, tree, gitdir)
        names = "\n".join("- " + t for t in inst["fail_to_pass"][:20])
        d = ask(model, PROMPT.format(tests=names, files=", ".join(inst["tests_run"])), tree, budget, limit)
        used = d.get("modelUsage") or {}
        rec.update(resolved_model=max(used, key=lambda m: used[m].get("outputTokens", 0)) if used else None,
                   turns=d.get("num_turns"), cost_usd=round(d.get("total_cost_usd") or 0, 4),
                   output_tokens=sum(u.get("outputTokens", 0) for u in used.values()),
                   stop=d.get("subtype"), summary=(d.get("result") or "")[:400])
        if d.get("is_error"):
            rec["error"] = (d.get("result") or d.get("subtype") or "error")[:300]
        run(git + ["add", "-N", "."], cwd=tree, timeout=300)
        rc, names = run(git + ["diff", "--name-only"], cwd=tree)
        changed = [n for n in names.splitlines() if n]
        rec["edited_tests"] = [n for n in changed if n in tests]
        code = [n for n in changed if n not in tests]
        if code:
            p = subprocess.run(git + ["diff", "--binary", "--"] + code, cwd=tree, capture_output=True, text=True)
            rec["patch"] = p.stdout
    except subprocess.TimeoutExpired:
        rec["error"] = "time limit"
    except Exception as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    rec["seconds"] = round(time.time() - t0, 1)
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("root"), ap.add_argument("sample"), ap.add_argument("out")
    ap.add_argument("--model", required=True)
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--budget-usd", type=float, default=2.0, help="per instance")
    ap.add_argument("--time-limit", type=int, default=900, help="seconds per instance")
    ap.add_argument("--stop-after-errors", type=int, default=4, help="consecutive, e.g. a usage limit")
    a = ap.parse_args()
    done = set()
    if os.path.exists(a.out):
        for line in open(a.out):
            r = json.loads(line)
            if not r["error"]:
                done.add((r["repo"], r["number"], r["model"]))
    todo = [i for i in json.load(open(a.sample)) if (i["repo"], i["number"], a.model) not in done]
    todo = todo[:a.limit] if a.limit else todo
    print(f"{a.model}: {len(todo)} to predict, {len(done)} on record", flush=True)
    cost = bad = 0
    with cf.ThreadPoolExecutor(a.workers) as pool, open(a.out, "a") as out:
        pending, queue = set(), list(todo)
        while queue or pending:
            while queue and len(pending) < a.workers and bad < a.stop_after_errors:
                pending.add(pool.submit(predict, (a.root, queue.pop(0), a.model, a.budget_usd, a.time_limit)))
            if not pending:
                break
            finished, pending = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for fut in finished:
                r = fut.result()
                out.write(json.dumps(r) + "\n")
                out.flush()
                cost += r.get("cost_usd") or 0
                bad = bad + 1 if r["error"] else 0
                print(f"{r['repo']}#{r['number']}  {len(r['patch'])} chars  {r.get('turns')} turns  "
                      f"${r.get('cost_usd') or 0:.3f}  {r['seconds']:.0f}s  {r['error'] or ''}", flush=True)
    print(f"spent ${cost:.2f} at list price" + (f"; stopped after {bad} errors in a row" if queue else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
