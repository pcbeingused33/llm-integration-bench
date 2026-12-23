#!/usr/bin/env python3
"""Try to turn a merged fix into a runnable benchmark instance, and say exactly why not.

An instance is valid only if, at the base commit of the pull request:
    base + test half of the change              -> some test FAILS
    base + test half + code half of the change  -> that same test PASSES, and nothing that
                                                   passed at base fails now
and both results hold on a second run. The tests that go from failing to passing are the
instance's `fail_to_pass` list; they are what a candidate patch is graded on.

Outcomes, which matter as much as the pass count:
    REPRODUCED              a valid instance
    TEST_PASSES_AT_BASE     the test does not actually catch the bug (not an instance)
    STILL_FAILS_AFTER_FIX   tests ran, and none goes from failing to passing with the fix
    NO_FIX_COMMIT           no commits on the branch isolate the PR's recorded change
    SPLIT_FAIL              the fix does not contain both a test half and a code half
    APPLY_FAIL              the split diff does not apply to the base tree
    SKIPPED                 the tests ran and skipped themselves (a service or key is missing)
    RUNNER_ERROR            no test ran, before or after: an environment problem, not a verdict
    FLAKY                   reproduced once, but the result did not repeat on a second run
    SETUP_FAIL              dependencies could not be resolved at the base commit
    NO_RUNNER               no test command could be determined for this project
    TIMEOUT

Used by run_pool.py (which runs it over a pool) and grade.py (which scores a model's patch).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runners  # noqa: E402
from runners import BUILD_T, CLONE_T, run  # noqa: E402

HARNESS = 3
REPOS_CONFIG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "repos.json")


def numstat(dest, base, head, files):
    rc, out = run(["git", "diff", "--numstat", base, head, "--"] + list(files), cwd=dest)
    if rc != 0:
        return None
    stat = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            stat[parts[2]] = (int(parts[0]), int(parts[1]))
    return stat


def resolve_instance(repo, number, dest, recorded_files, merged_at=None):
    """Find the base and head that isolate exactly this pull request's change.

    The pull request branch is not a clean base: the pipeline merges `main` into its own
    branches, so the head's first parent carries unrelated drift (on k8sgpt#1905 it brought 14
    files instead of 2). Two strategies, both checked against the line counts GitHub recorded
    per file for the pull request, which is an oracle independent of the git history:

    1. a single commit whose own diff touches exactly the recorded file set (squashed PRs);
    2. otherwise the run of commits at the branch tip, walked with --first-parent so that
       commits arriving through merges of `main` are excluded, for as long as every file a
       commit touches is one the pull request recorded. The run stops at the first commit
       that touches anything else, which is where the branch's own work ends and `main`'s
       history begins (on a rebased branch that history is on the first-parent line too).
       Base is the parent of the oldest commit in the run, head is the branch tip.

    An instance is returned only if its added and deleted lines match the recorded ones, file
    by file, within a small tolerance (see `faithful`). Beyond it, history and record disagree
    and the instance is not trusted.
    """
    url = f"https://github.com/{repo}"
    os.makedirs(dest, exist_ok=True)
    run(["git", "init", "-q"], cwd=dest)
    run(["git", "remote", "add", "origin", url], cwd=dest)
    rc, _ = run(["git", "fetch", "-q", "--depth", "150", "origin",
                 f"refs/pull/{number}/head"], cwd=dest, timeout=CLONE_T)
    if rc != 0:
        return None, None, "pull/N/head could not be fetched", None
    run(["git", "update-ref", "refs/prhead", "FETCH_HEAD"], cwd=dest)

    by_patches = resolve_by_patches(dest, recorded_files)
    if by_patches:
        sha, texts, how = by_patches
        return sha, "FETCH_HEAD", how, texts
    if merged_at:
        upstream = resolve_on_upstream(dest, recorded_files, merged_at)
        if upstream:
            sha, texts, how = upstream
            return sha, "FETCH_HEAD", how, texts

    want = {f["filename"]: (f.get("additions", 0), f.get("deletions", 0)) for f in recorded_files}
    names = set(want)

    def faithful(base, head, files):
        """(ok, drift): do the line counts match the recorded ones, within a small tolerance?

        Drift is the total absolute difference in added and deleted lines. A few lines of it
        are expected (a line `main` gained identically, a file GitHub counted at another
        moment) and the test, not this check, decides validity. Large drift means unrelated
        history came along, and the instance is refused. The value is recorded either way.
        """
        got = numstat(dest, base, head, files)
        if got is None:
            return False, None
        drift = sum(abs(got.get(k, (0, 0))[0] - want[k][0]) + abs(got.get(k, (0, 0))[1] - want[k][1])
                    for k in files if k in want)
        total = sum(want[k][0] + want[k][1] for k in files if k in want)
        return drift <= max(2, int(0.05 * total)), drift

    rc, out = run(["git", "rev-list", "--no-merges", "--max-count=60", "refs/prhead"], cwd=dest)
    if rc != 0:
        return None, None, "history of the pull request head is unreadable", None
    for sha in out.split():
        rc, ns = run(["git", "diff", "--name-only", sha + "^", sha], cwd=dest)
        if rc == 0 and set(ns.split()) == names:
            ok, drift = faithful(sha + "^", sha, names)
            if ok:
                return sha + "^", sha, f"single commit, file set matches, line drift {drift}", None

    rc, out = run(["git", "rev-list", "--first-parent", "--no-merges", "--max-count=60",
                   "refs/prhead"], cwd=dest)
    run_of_pr = []
    for sha in out.split():
        rc, ns = run(["git", "diff", "--name-only", sha + "^", sha], cwd=dest)
        if rc != 0:
            break
        touched = set(ns.split())
        if not touched:
            continue
        if not touched <= names:
            break
        run_of_pr.append(sha)
    if run_of_pr:
        base, head = run_of_pr[-1] + "^", "refs/prhead"
        ok, drift = faithful(base, head, names)
        if ok:
            return base, head, f"{len(run_of_pr)} commits at the branch tip, line drift {drift}", None
        return None, None, (f"candidate range found but its line counts differ from the "
                            f"recorded ones by {drift} lines: history and record disagree"), None
    return None, None, "no commit at the branch tip stays within the recorded files", None


def split_diff(dest, base, head, test_files, files):
    """The change restricted to the recorded files, split into its test half and code half."""
    tset = set(test_files)
    tests = [f for f in files if f in tset]
    code = [f for f in files if f not in tset]
    if not tests or not code:
        return None, None
    rc1, tp = run(["git", "diff", base, head, "--"] + tests, cwd=dest)
    rc2, cp = run(["git", "diff", base, head, "--"] + code, cwd=dest)
    if rc1 != 0 or rc2 != 0 or not tp.strip() or not cp.strip():
        return None, None
    return tp, cp



# ---- isolating the change from GitHub's recorded per-file patches -------------------------
# Inferring the change from commit structure fails on merges of main, rebased branches and
# squashes (12% of wave 1). GitHub recorded each file's patch for the pull request, and that
# patch is exactly the change. Its preimage (context and deleted lines, at their old line
# numbers) can be checked against the real file at any ancestor of the branch, so the base is
# found by content, not by guessing which commits belong to the pull request.

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def preimage_hunks(patch):
    """[(old_start, [old lines])] from a unified-diff body, or None if it is not parseable."""
    hunks, cur = [], None
    # split on "\n" only: str.splitlines() also splits on form feeds and unicode separators
    # that real source files contain, which would shift every line after them.
    for line in patch.split("\n"):
        mo = HUNK.match(line)
        if mo:
            cur = [int(mo.group(1)), []]
            hunks.append(cur)
        elif cur is None:
            return None
        elif line.startswith("\\"):
            continue
        elif line[:1] in (" ", "-"):
            cur[1].append(line[1:])
        elif line[:1] == "+":
            continue
        elif line == "":
            cur[1].append("")
        else:
            return None
    return [(a, b) for a, b in hunks]


def patch_text(f):
    """A git-applicable patch for one recorded file entry, or None if it cannot be built."""
    body, name, status = f.get("patch"), f["filename"], f.get("status")
    if not body or status not in ("modified", "added", "removed"):
        return None
    old = "/dev/null" if status == "added" else f"a/{name}"
    new = "/dev/null" if status == "removed" else f"b/{name}"
    head = f"diff --git a/{name} b/{name}\n"
    if status == "added":
        head += "new file mode 100644\n"
    if status == "removed":
        head += "deleted file mode 100644\n"
    return head + f"--- {old}\n+++ {new}\n" + body.rstrip("\n") + "\n"


def preimage_matches(dest, sha, f):
    """Does file `f`'s recorded preimage match the file as it is at commit `sha`?"""
    name, status = f["filename"], f.get("status")
    rc, content = run(["git", "show", f"{sha}:{name}"], cwd=dest)
    if status == "added":
        return rc != 0
    if rc != 0:
        return False
    hunks = preimage_hunks(f.get("patch") or "")
    if not hunks:
        return False
    lines = content.split("\n")
    for start, old in hunks:
        if [l.rstrip("\r") for l in lines[start - 1:start - 1 + len(old)]] != \
                [l.rstrip("\r") for l in old]:
            return False
    return True


def resolve_on_upstream(dest, recorded, merged_at):
    """Fallback: look for the base in the upstream default branch just before the merge.

    GitHub computes a merged pull request's recorded diff against the base branch as it was at
    merge time, which can be newer than any state the contributor's branch ever contained (the
    branch was last synced weeks earlier). The recorded preimage then exists only on the
    upstream branch. We fetch that branch from shortly before `merged_at` and take the newest
    commit not after the merge whose content matches every recorded preimage: the state just
    before the change landed.
    """
    import datetime as _dt
    try:
        t = _dt.datetime.fromisoformat(merged_at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    since = (t - _dt.timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
    until = (t + _dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rc, _ = run(["git", "fetch", "-q", f"--shallow-since={since}", "origin", "HEAD"],
                cwd=dest, timeout=CLONE_T)
    if rc != 0:
        return None
    texts = {}
    for f in recorded:
        t_ = patch_text(f)
        if t_ is None:
            return None
        texts[f["filename"]] = t_
    rc, out = run(["git", "rev-list", "--first-parent", f"--before={until}", "--max-count=500",
                   "FETCH_HEAD"], cwd=dest)
    if rc != 0:
        return None
    for i, sha in enumerate(out.split()):
        if all(preimage_matches(dest, sha, f) for f in recorded):
            return sha, texts, f"upstream default branch, {i} commits before the merge"
    return None


def resolve_by_patches(dest, recorded):
    """(base sha, {filename: patch text}, how) or None.

    Walks the branch's first-parent line from the tip downward; the first commit whose content
    matches every recorded preimage is the base. Going down from the tip, commits that already
    contain part of the change do not match, so the first match is the state just before it.
    """
    texts = {}
    for f in recorded:
        t = patch_text(f)
        if t is None or preimage_hunks(f.get("patch") or "") is None and f.get("status") != "added":
            return None
        texts[f["filename"]] = t
    rc, out = run(["git", "rev-list", "--first-parent", "--max-count=140", "refs/prhead"], cwd=dest)
    if rc != 0:
        return None
    for i, sha in enumerate(out.split()):
        if all(preimage_matches(dest, sha, f) for f in recorded):
            return sha, texts, f"recorded patches, base {i} commits below the tip"
    return None


def revert_patch(dest, patch, tag):
    path = os.path.join(dest, f".instance-{tag}-revert.patch")
    open(path, "w").write(patch)
    rc, out = run(["git", "apply", "-R", "--whitespace=nowarn", path], cwd=dest)
    return rc == 0, out


def apply_patch(dest, patch, tag):
    path = os.path.join(dest, f".instance-{tag}.patch")
    open(path, "w").write(patch)
    for extra in ([], ["-3"]):
        rc, out = run(["git", "apply", "--whitespace=nowarn"] + extra + [path], cwd=dest)
        if rc == 0:
            return True, ""
    return False, out


# ---- one instance -------------------------------------------------------------------------

class Stop(Exception):
    """An outcome that ends the instance: Stop(outcome, detail)."""


def counts(ev):
    v = list(ev["tests"].values())
    return dict(ran=len(v) - v.count("skip"), failed=v.count("fail"), skipped=v.count("skip"),
                errored=ev["errored"], **({"healed": ev["healed"]} if ev.get("healed") else {}))


def compare(before, after):
    """(fail_to_pass, pass_to_fail). A test missing at base counts as failing there only when
    something could not load at base, which is what a test of code that does not exist yet does."""
    b, a = before["tests"], after["tests"]
    absent_fails = before["errored"] or not any(v != "skip" for v in b.values())
    f2p = sorted(t for t, v in a.items() if v == "pass"
                 and (b.get(t) == "fail" or (t not in b and absent_fails)))
    return f2p, sorted(t for t, v in a.items() if v == "fail" and b.get(t) == "pass")


class Instance:
    """A checked-out instance: the base tree with the test half applied, dependencies installed."""

    def __init__(self, inst, root, workdir, caches, rec):
        self.rec, repo, number = rec, inst["repo"], inst["number"]
        self.dest = os.path.join(workdir, repo.replace("/", "__") + f"-{number}")
        shutil.rmtree(self.dest, ignore_errors=True)
        self.config = {}
        if os.path.exists(REPOS_CONFIG):
            self.config = json.load(open(REPOS_CONFIG)).get(repo, {})
        self.caches = caches
        with open(os.path.join(root, f"fixes/{repo}/{number}.json")) as f:
            fx = json.load(f)
        self.test_files = fx.get("test_files") or []
        self.recorded = fx.get("files") or []
        self.merged_at = fx.get("merged_at")
        self.resolve(repo, number, self.merged_at)
        self.runner = None

    def resolve(self, repo, number, merged_at):
        files = [f["filename"] for f in self.recorded]
        base, head, how, texts = resolve_instance(repo, number, self.dest, self.recorded, merged_at)
        if not base:
            raise Stop("NO_FIX_COMMIT", how)
        self.rec["resolved_by"] = how
        if texts:
            tset = set(self.test_files)
            self.test_patch = "".join(t for n, t in texts.items() if n in tset)
            self.code_patch = "".join(t for n, t in texts.items() if n not in tset)
        else:
            self.test_patch, self.code_patch = split_diff(self.dest, base, head, self.test_files, files)
        if not self.test_patch or not self.code_patch:
            raise Stop("SPLIT_FAIL", f"no test half or no code half: files={files}")
        _, sha = run(["git", "rev-parse", base], cwd=self.dest)
        self.rec["base"] = sha.strip()
        rc, _ = run(["git", "checkout", "-q", "-f", base], cwd=self.dest)
        if rc != 0:
            raise Stop("NO_FIX_COMMIT", "base commit not checkoutable (shallow)")
        if os.path.exists(os.path.join(self.dest, ".gitmodules")):
            run(["git", "submodule", "update", "-q", "--init", "--depth", "1"], cwd=self.dest, timeout=CLONE_T)
        ok, err = apply_patch(self.dest, self.test_patch, "test")
        if not ok:
            raise Stop("APPLY_FAIL", "test patch: " + err[-400:])

    def setup(self):
        picked = runners.pick_tests(self.dest, self.test_files)
        if not picked:
            exts = sorted({os.path.splitext(t)[1] or t for t in self.test_files})
            raise Stop("NO_RUNNER", f"no runner for test files of type {exts}")
        lang, setup, tests = picked
        self.rec.update(runner_lang=lang, tests_run=tests)
        # config/repos.json covers what cannot be inferred: `env`, the `package` that a test belongs
        # to when it does not sit inside it, commands to run `after` the install, and `exclusive` for
        # tests that listen on a fixed port
        more = {}
        if lang == "Python":
            more = {"package": d for prefix, d in (self.config.get("package") or {}).items()
                    if tests[0].startswith(prefix)}
            more["asof"] = self.merged_at
        # rustup installs the toolchain a project pins on first use, and two workers at it break each other
        _, pins = run(["git", "ls-files", "rust-toolchain", "rust-toolchain.toml", "*/rust-toolchain", "*/rust-toolchain.toml"], cwd=self.dest)
        for pin in pins.split()[:3] if shutil.which("rustup") else []:
            with runners.locked(os.path.join(tempfile.gettempdir(), "bench-rustup")):
                run(["rustup", "show"], cwd=os.path.dirname(os.path.join(self.dest, pin)), timeout=600)
                run(["rustc", "--version"], cwd=os.path.dirname(os.path.join(self.dest, pin)), timeout=600)
        extra = {k: v.replace("{repo}", self.dest) for k, v in (self.config.get("env") or {}).items()}
        saved = {k: os.environ.get(k) for k in extra}
        os.environ.update(extra)
        try:
            ok, log, runner = setup(self.dest, tests, self.caches[lang], **more)
        finally:
            for k, v in saved.items():
                os.environ.pop(k) if v is None else os.environ.update({k: v})
        if not ok or runner is None:
            raise Stop("NO_RUNNER" if "unsupported test runner" in (log or "") else "SETUP_FAIL", (log or "")[-600:])
        runner.env.update(extra)
        self.runner, self.built_with = runner, None
        for argv in self.config.get("after") or []:
            run(argv, cwd=self.dest, timeout=2400, env=runner.env)
        # `run_in`: tests of one package that only another one's configuration can run
        for prefix, where in (self.config.get("run_in") or {}).items():
            if tests[0].startswith(prefix):
                moved = {os.path.relpath(t, runner.cwd or "."): os.path.relpath(t, where) for t in tests}
                runner.argv, runner.cwd = [moved.get(a, a) for a in runner.argv], where
        self.rec.update(runner=runner.kind, cmd=runners.command(runner))

    def build(self, cwd, argv):
        rc, _ = run(argv, cwd=os.path.join(self.dest, cwd), timeout=BUILD_T, env=self.runner.env)
        return rc == 0

    def test(self, what):
        if self.built_with:
            self.build(*self.built_with)
        # tests that listen on a fixed port cannot run beside themselves
        with runners.locked(os.path.join(tempfile.gettempdir(), "bench-one-at-a-time")) if self.config.get("exclusive") \
                else contextlib.nullcontext():
            rc, ev, tail = runners.execute(self.runner, self.dest)
        # A test that cannot even load (a workspace package imported as built, a generated
        # module) is not a verdict. Build lazily, only when that is what happened.
        if ev is not None and not ev["tests"] and rc != 0 and not self.built_with:
            for b in self.runner.builds:
                if self.build(*b):
                    self.built_with = b
                    self.rec["build"] = " ".join(b[1])
                    rc, ev, tail = runners.execute(self.runner, self.dest)
                    if ev is None or ev["tests"]:
                        break
        if ev is None:
            raise Stop("TIMEOUT", f"{what} timed out")
        ev["rc"], ev["tail"] = rc, tail
        return ev

    def code(self, forward=True):
        ok, err = (apply_patch if forward else revert_patch)(self.dest, self.code_patch, "code")
        if not ok and forward:
            raise Stop("APPLY_FAIL", "code patch: " + err[-400:])
        return ok

    def close(self):
        shutil.rmtree(self.dest, ignore_errors=True)


def verdict(rec, before, after):
    """fail_to_pass, or Stop with the reason there is none."""
    f2p, p2f = compare(before, after)
    rec["before"], rec["after"] = counts(before), counts(after)
    if f2p and not p2f:
        return f2p
    b, a = rec["before"], rec["after"]
    if p2f:
        raise Stop("STILL_FAILS_AFTER_FIX", f"{len(p2f)} tests pass at base and fail with the fix: {p2f[:3]}")
    if not b["ran"] and not a["ran"]:
        if a["skipped"]:
            raise Stop("SKIPPED", f"all {a['skipped']} tests skip themselves")
        raise Stop("RUNNER_ERROR", "no test ran after the fix either: " + (after["why"] or after["tail"][-400:]))
    if not b["failed"] and not b["errored"]:
        raise Stop("TEST_PASSES_AT_BASE", "tests pass without the fix, so they do not catch the bug")
    raise Stop("STILL_FAILS_AFTER_FIX", after["why"] or after["tail"][-400:])


def one(inst, root, workdir, caches):
    rec = dict(repo=inst["repo"], number=inst["number"], lang=inst["lang"], title=inst["title"],
               url=inst.get("url"), harness=HARNESS, outcome=None, detail="")
    t0, it = time.time(), None
    logs = os.environ.get("BENCH_LOGS")
    if logs:
        os.makedirs(logs, exist_ok=True)
        runners.LOG = os.path.join(logs, inst["repo"].replace("/", "__") + f"-{inst['number']}.log")
    try:
        it = Instance(inst, root, workdir, caches, rec)
        it.setup()
        before = it.test("the test run before the fix")
        it.code()
        after = it.test("the test run after the fix")
        f2p = verdict(rec, before, after)
        # What KIND of failure matters for how the instance can be used: a test that ran and failed
        # is the strongest signal; one that could not load, because it uses something the fix adds,
        # is legitimate but weaker.
        failed_at_base = [t for t in f2p if before["tests"].get(t) == "fail"]
        # A result seen once is not yet a result: run the fixed state again, then take the code
        # half back out and run the base again.
        after2 = it.test("the second run after the fix")
        if not it.code(forward=False):
            raise Stop("APPLY_FAIL", "the code half could not be reverted to run the base again")
        before2 = it.test("the second run before the fix")
        again, _ = compare(before2, after2)
        stable = sorted(set(f2p) & set(again))
        if not stable:
            raise Stop("FLAKY", "the result did not repeat on a second run")
        rec.update(outcome="REPRODUCED", detail="fails at base, passes with the fix",
                   fail_kind="assertion" if set(failed_at_base) & set(stable) else "could_not_load",
                   fail_to_pass=stable[:50], fail_to_pass_count=len(stable),
                   dropped_as_flaky=len(set(f2p) - set(stable)),
                   all_pass_after=not rec["after"]["failed"] and not rec["after"]["errored"])
    except Stop as s:
        rec.update(outcome=s.args[0], detail=s.args[1])
    except Exception as exc:
        rec.update(outcome="ERROR", detail=f"{type(exc).__name__}: {exc}")
    finally:
        if it:
            it.close()
        shutil.rmtree(os.path.join(workdir, inst["repo"].replace("/", "__") + f"-{inst['number']}"),
                      ignore_errors=True)
        rec["seconds"] = round(time.time() - t0, 1)
        if runners.LOG and rec["outcome"] == "REPRODUCED" and os.path.exists(runners.LOG):
            os.remove(runners.LOG)
    return rec
