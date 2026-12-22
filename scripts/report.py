#!/usr/bin/env python3
"""Rebuild everything the repository publishes from the results on record: the manifest
(data/instances.jsonl), RESULTS.md, taxonomy.md and the figures in README.md. No figure on those
pages is typed by hand.

Usage: report.py <merge-log-data> <scored.json> [--corpus-commit SHA] [--toolchain FILE...]
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import classify  # noqa: E402
import run_pool  # noqa: E402
import taxonomy  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = "https://github.com/pcbeingused33"
OUTCOMES = [
    ("SETUP_FAIL", "Dependencies did not install at the base commit"),
    ("RUNNER_ERROR", "No test ran, before or after the fix: an environment problem"),
    ("STILL_FAILS_AFTER_FIX", "Tests ran and none goes from failing to passing"),
    ("SKIPPED", "The tests skip themselves (a service, key or platform is missing)"),
    ("NO_RUNNER", "A kind of test with no runner here"),
    ("TEST_PASSES_AT_BASE", "The test passes without the fix, so it does not catch the bug"),
    ("NO_FIX_COMMIT", "The change could not be isolated from the branch"),
    ("APPLY_FAIL", "A half of the change does not apply cleanly"),
    ("SPLIT_FAIL", "No test half or no code half"),
    ("FLAKY", "The result did not repeat"),
    ("TIMEOUT", "Time limit exceeded"),
    ("ERROR", "The harness itself failed"),
]


def path(*p):
    return os.path.join(ROOT, *p)


def load(p, default):
    return json.load(open(p)) if os.path.exists(p) else default


def pct(k, n):
    return f"{100 * k / n:.0f}%" if n else "-"


def interval(k, n, z=1.96):
    """Wilson 95% interval, as text."""
    if not n:
        return "-"
    p, d = k / n, 1 + z * z / n
    mid, half = (p + z * z / (2 * n)) / d, z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return f"{100 * (mid - half):.0f}% to {100 * (mid + half):.0f}%"


def table(head, rows):
    return ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)] + \
           ["| " + " | ".join(str(c) for c in r) + " |" for r in rows] + [""]


def manifest(corpus, scored, pool):
    out = []
    for key, r in sorted(pool.items()):
        if r["outcome"] != "REPRODUCED":
            continue
        fx, s = classify.load(corpus, *key) or {}, scored[key]
        category = classify.classify(fx)[0] if fx else s["category"]
        out.append(dict(
            instance_id=f"{key[0].replace('/', '__')}-{key[1]}", repo=key[0], pull_request=key[1],
            url=r["url"], title=r["title"], merged_at=fx.get("merged_at"), category=category,
            provider_facing=category not in (classify.NOT_PROVIDER, "Documentation"),
            repo_language=r["lang"], runner_language=r["runner_lang"], runner=r["runner"],
            repo_stars=s["stars"], code_lines_changed=s["code_churn"], base_commit=r["base"],
            base_found_in="upstream default branch" if r["resolved_by"].startswith("upstream") else "pull request branch",
            test_files=r["tests_run"], fail_kind=r["fail_kind"], fail_to_pass=r["fail_to_pass"],
            fail_to_pass_count=r["fail_to_pass_count"], tests_at_base=r["before"], tests_with_fix=r["after"],
            all_pass_with_fix=r["all_pass_after"]))
    return out


def evaluation():
    """(rows per model, sample size, ungradeable instances) from eval/, or None."""
    grades = path("eval", "grades.jsonl")
    if not os.path.exists(grades):
        return None
    sample = load(path("eval", "sample.json"), [])
    rows = [json.loads(line) for line in open(grades)]
    # a bug counts only when every model has a grade for it, so that all are scored on the same set
    names = {r["model"] for r in rows}
    graded = collections.defaultdict(set)
    for r in rows:
        if r["status"] != "ungradeable":
            graded[(r["repo"], r["number"])].add(r["model"])
    bad = {(s["repo"], s["number"]) for s in sample} - {k for k, v in graded.items() if v == names}
    by = collections.defaultdict(list)
    for r in rows:
        if (r["repo"], r["number"]) not in bad:
            by[r["model"]].append(r)
    spent = collections.defaultdict(list)
    pdir = path("eval", "predictions")
    for name in sorted(os.listdir(pdir)):
        for line in open(os.path.join(pdir, name)):
            p = json.loads(line)
            if not p["error"] and (p["repo"], p["number"]) not in bad:
                spent[p["model"]].append(p)
    models = []
    for m, rs in by.items():
        k, n = sum(r["resolved"] for r in rs), len(rs)
        ps = spent[m]
        models.append(dict(model=m, resolved=k, n=n, statuses=collections.Counter(r["status"] for r in rs), rows=rs,
                           cost=sum(p.get("cost_usd") or 0 for p in ps) / max(1, len(ps)),
                           seconds=sorted(p["seconds"] for p in ps)[len(ps) // 2] if ps else 0))
    models.sort(key=lambda m: -m["resolved"])
    return dict(models=models, sample=sample, bad=len(bad))


def eval_table(ev):
    return table(["Model", "Resolved", "Rate", "95% interval", "Mean cost per bug"],
                 [[f"`{m['model']}`", f"{m['resolved']} of {m['n']}", pct(m["resolved"], m["n"]),
                   interval(m["resolved"], m["n"]), f"${m['cost']:.2f}"] for m in ev["models"]])


def results(inst, pool, ev, meta):
    n, k = len(pool), len(inst)
    layer = [i for i in inst if i["provider_facing"]]
    L = ["# Results", "",
         f"Generated by `scripts/report.py` on {meta['date']} from `results/pool.jsonl`, against "
         f"[`merge-log-data`]({REPO}/merge-log-data) at `{meta['corpus_commit'][:12]}`. Updated daily.", "",
         "## Reproduction", "",
         f"**{k:,} of the {n:,} fixes attempted ({pct(k, n)}) are runnable instances**, in "
         f"{len({i['repo'] for i in inst})} repositories: at the base commit some test of the pull request fails, "
         "with the fix it passes, nothing that passed before fails, and both results hold on a second run. "
         f"{len(layer):,} of them are provider-facing (the change touches the code that talks to a model).", ""]
    per = collections.defaultdict(lambda: [0, 0])
    for r in pool.values():
        g = per[r.get("runner_lang") or r["lang"]]
        g[1] += 1
        g[0] += r["outcome"] == "REPRODUCED"
    small = [v for lang, v in per.items() if v[1] < 10]
    rows = [[lang, a, b, pct(a, b)] for lang, (a, b) in sorted(per.items(), key=lambda x: -x[1][0]) if b >= 10]
    if small:
        rows.append(["Others", sum(v[0] for v in small), sum(v[1] for v in small),
                     pct(sum(v[0] for v in small), sum(v[1] for v in small))])
    L += table(["Language of the test", "Instances", "Attempted", "Yield"], rows)
    cats = collections.Counter(i["category"] for i in inst)
    L += table(["Category, read from the diff", "Instances"], cats.most_common())
    kinds = collections.Counter(i["fail_kind"] for i in inst)
    top = collections.Counter(i["repo"] for i in inst).most_common()
    L += [f"- {kinds['assertion']:,} fail at base in a test that ran. In the other {kinds['could_not_load']:,} the test "
          "could not load or compile at base, because it uses something the fix adds: a weaker signal.",
          f"- In {sum(i['all_pass_with_fix'] for i in inst):,} every test that ran passes with the fix. In the rest, other "
          "tests of the same files or package fail before and after, for reasons unrelated to the fix.",
          f"- The five largest repositories hold {pct(sum(c for _, c in top[:5]), k)} of the instances. A cap of 10 per "
          f"repository would leave {sum(min(c, 10) for _, c in top):,}.",
          f"- {sum(i['code_lines_changed'] < 20 for i in inst):,} change fewer than 20 lines of code.", ""]
    out = collections.Counter(r["outcome"] for r in pool.values())
    L += ["### The rest", ""]
    L += table(["Count", "Outcome", "Meaning"], [[out[o], f"`{o}`", why] for o, why in OUTCOMES if out[o]])
    old = [json.loads(line) for line in open(path("archive", "v0.1", "data", "instances_2026-11-20.jsonl"))]
    tried = [o for o in old if (o["repo"], o["pull_request"]) in pool]
    if tried:
        still = sum(pool[(o["repo"], o["pull_request"])]["outcome"] == "REPRODUCED" for o in tried)
        L += [f"Of the {len(old)} instances of version 0.1, run on another machine in November, {len(tried)} have been run "
              f"again and {still} ({pct(still, len(tried))}) reproduce here too.", ""]
    if ev:
        L += ["## Models", "", open(path("eval", "METHOD.md")).read().strip(), ""]
        L += eval_table(ev)
        names = [m["model"] for m in ev["models"]]
        by_lang, by_cat = {}, {}
        info = {(s["repo"], s["number"]): s for s in ev["sample"]}
        for m in ev["models"]:
            for r in m["rows"]:
                s = info[(r["repo"], r["number"])]
                for d, key in ((by_lang, s["lang"]), (by_cat, s["category"])):
                    c = d.setdefault(key, {}).setdefault(m["model"], [0, 0])
                    c[0] += r["resolved"]
                    c[1] += 1
        for title, d in (("Language", by_lang), ("Category", by_cat)):
            L += table([title, "Bugs"] + [f"`{m}`" for m in names],
                       [[g, max(c[1] for c in v.values())] + [v.get(m, [0, 0])[0] for m in names]
                        for g, v in sorted(d.items(), key=lambda x: -max(c[1] for c in x[1].values()))])
        labels = {"still_failing": "a target test still fails", "breaks_tests": "a passing test breaks",
                  "no_patch": "no change made", "does_not_apply": "patch does not apply", "timeout": "time limit"}
        L += ["What the unresolved ones did:", ""]
        L += table(["Model"] + list(labels.values()),
                   [[f"`{m['model']}`"] + [m["statuses"][s] for s in labels] for m in ev["models"]])
        solved = collections.Counter((r["repo"], r["number"]) for m in ev["models"] for r in m["rows"] if r["resolved"])
        total = {(r["repo"], r["number"]) for m in ev["models"] for r in m["rows"]}
        L += [f"{sum(solved[t] == len(names) for t in total)} of the {len(total)} bugs are resolved by every model and "
              f"{sum(solved[t] == 0 for t in total)} by none. {ev['bad']} of the {len(ev['sample'])} sampled bugs are left "
              "out: the merged fix did not repeat on the grading machine, or the repository could not be fetched.", ""]
    return "\n".join(L)


def readme_block(inst, pool, ev, meta):
    layer = sum(i["provider_facing"] for i in inst)
    langs = collections.Counter(i["runner_language"] for i in inst).most_common()
    L = [f"_Updated {meta['date']}._", ""]
    L += table(["", ""], [
        ["Runnable instances", f"**{len(inst):,}** of {len(pool):,} merged fixes attempted ({pct(len(inst), len(pool))})"],
        ["Provider-facing", f"{layer:,}"],
        ["Repositories", len({i["repo"] for i in inst})],
        ["Languages", ", ".join(f"{a} {b:,}" for a, b in langs)]])
    if ev:
        L += [f"Models on {len(ev['sample']) - ev['bad']} provider-facing bugs merged since 1 December 2026, reading and "
              "editing only, one attempt:", ""] + eval_table(ev)
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("corpus"), ap.add_argument("scored")
    ap.add_argument("--corpus-commit", default="")
    ap.add_argument("--toolchain", nargs="*", default=[])
    a = ap.parse_args()
    scored_rows = json.load(open(a.scored))
    scored = {(r["repo"], r["number"]): r for r in scored_rows}
    pool = {k: r for k, r in run_pool.read_jsonl(path("results", "pool.jsonl")).items() if k in scored}
    meta = load(path("data", "corpus.json"), {})
    meta.update(date=datetime.date.today().isoformat(), corpus_commit=a.corpus_commit or meta.get("corpus_commit", ""),
                fixes_with_code=len(scored_rows), usable=sum(r["verdict"] != "no" for r in scored_rows),
                attempted=len(pool))
    chains = [load(t, {}) for t in a.toolchain if os.path.exists(t)]
    if chains:
        meta["toolchain"] = {k: re.sub(r"[^\w .+()\-:,/]", "", str(v))[:120] for k, v in chains[0].items() if k != "started"}
    inst = manifest(a.corpus, scored, pool)
    with open(path("data", "instances.jsonl"), "w") as f:
        f.writelines(json.dumps(i, ensure_ascii=False) + "\n" for i in inst)
    json.dump(meta, open(path("data", "corpus.json"), "w"), indent=1)
    ev = evaluation()
    open(path("RESULTS.md"), "w").write(results(inst, pool, ev, meta))
    taxonomy.write(a.corpus, scored_rows, pool, path("taxonomy.md"))
    readme = open(path("README.md")).read()
    block = readme_block(inst, pool, ev, meta)
    new = re.sub(r"(<!-- figures -->\n).*?(<!-- /figures -->)", lambda m: m.group(1) + block + "\n" + m.group(2),
                 readme, flags=re.S)
    open(path("README.md"), "w").write(new)
    print(f"{len(inst)} instances of {len(pool)} attempted; evaluation: {'yes' if ev else 'not yet'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
