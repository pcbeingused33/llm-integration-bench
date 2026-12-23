#!/usr/bin/env python3
"""Per-language setup, test commands and result parsing for the reproduction harness.

Every `setup_*` takes (dest, tests, cache) and returns (ok, log, Runner or None). A Runner knows
the command, its environment, optional builds to try when nothing could load, and how to read the
result. Results are always per test and read from machine-readable output (or, for cargo and
minitest, from their stable per-test lines), never from the exit code: a non-zero exit means a
failing assertion, a startup error, a bad flag and a missing dependency alike.

Evidence is a dict:
    tests    {test id: "pass" | "fail" | "skip"}
    errored  something could not load, compile or start
    why      the first message that explains a failure, for the record
"""
from __future__ import annotations

import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

CLONE_T, SETUP_T, TEST_T, BUILD_T = 600, 1500, 900, 900


def run(cmd, cwd=None, timeout=300, env=None):
    """(exit code, combined output). The whole process group is killed on timeout, because test
    runners leave children behind that would hold the output pipe open."""
    # what the CI service sets about itself is not part of an instance's environment
    e = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "RUNNER_", "ACTIONS_"))}
    e.update(env or {})
    e.setdefault("GIT_TERMINAL_PROMPT", "0")
    p = subprocess.Popen(cmd, cwd=cwd, env=e, shell=isinstance(cmd, str), text=True, errors="replace",
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        if p.returncode:
            keep_log(cmd, cwd, p.returncode, out or "")
        return p.returncode, out or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except ProcessLookupError:
            pass
        try:
            out, _ = p.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            out = ""
        keep_log(cmd, cwd, 124, out or "")
        return 124, "TIMEOUT"


LOG = None  # where the commands that fail leave their output, for whoever looks into an instance


def keep_log(cmd, cwd, rc, out):
    if LOG:
        with open(LOG, "a", errors="replace") as f:
            said = out if len(out) < 12000 else out[:4000] + "\n[...]\n" + out[-8000:]
            f.write(f"\n$ {cmd if isinstance(cmd, str) else shlex.join(cmd)}\n# in {cwd}, exit {rc}\n{said}\n")


@dataclass
class Runner:
    kind: str
    argv: list
    env: dict = field(default_factory=dict)
    cwd: str = ""
    builds: list = field(default_factory=list)
    out: str = ""          # result file or glob, when the runner writes one
    venv: str = ""
    peers: list = field(default_factory=list)  # (directory, install command) that adds npm peer dependencies


def evidence(tests=None, errored=False, why=""):
    return dict(tests=tests or {}, errored=errored, why=" ".join(why.split())[:420])


def read(path):
    try:
        return open(path, errors="replace").read()
    except OSError:
        return ""


@contextlib.contextmanager
def locked(path):
    """One worker at a time, for what the workers share."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def nearest(dest, start, names):
    """The closest directory at or above `start` (relative to dest) holding one of `names`, which
    may be globs. None when there is none."""
    probe = start
    while True:
        for n in names:
            if glob.glob(os.path.join(glob.escape(os.path.join(dest, probe)), n)):
                return probe
        if not probe:
            return None
        probe = os.path.dirname(probe)


# ---- parsers ------------------------------------------------------------------------------

def parse_go(out):
    tests, errored, notes = {}, False, []
    pkg_fail, pkg_with_failed_test = set(), set()
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            if "build failed" in line or "setup failed" in line:
                errored = True
            if line.strip():
                notes.append(line.strip())
            continue
        if not isinstance(ev, dict):
            continue
        action, name, pkg, text = ev.get("Action"), ev.get("Test"), ev.get("Package", ""), ev.get("Output", "")
        if name and action in ("pass", "fail", "skip"):
            tests[f"{pkg}::{name}"] = action
            if action == "fail":
                pkg_with_failed_test.add(pkg)
        elif not name and action == "fail":
            pkg_fail.add(pkg)
        if action == "build-output" or "[build failed]" in text or "[setup failed]" in text:
            errored = True
        if text.strip() and (not name or "panic" in text or "Error" in text) and \
                not text.startswith(("ok ", "?", "=== ", "--- ", "PASS", "FAIL")):
            notes.append(text.strip())
    # a package that failed with no failed test in it did not get to run them
    if pkg_fail - pkg_with_failed_test:
        errored = True
    return evidence(tests, errored, " | ".join(notes[:8]))


def parse_junit(paths):
    tests, errored, why = {}, False, ""
    seen = False
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            continue
        seen = True
        for case in root.iter("testcase"):
            cls, name = case.get("classname") or case.get("class") or "", case.get("name") or ""
            state = "pass"
            for node in case:
                tag = node.tag.rsplit("}", 1)[-1]
                if tag in ("failure", "error"):
                    state = "fail"
                    said = [x[1:].strip() for x in (node.text or "").splitlines() if x.startswith("E  ")]
                    why = why or " | ".join(said[:4]) or (node.get("message") or "") + " " + (node.text or "")
                    # pytest reports a module that does not import as an error on a nameless case
                    if tag == "error" and (not cls or "collection" in (node.get("message") or "")
                                           or "ImportError" in (node.text or "")[:400]):
                        errored = True
                elif tag == "skipped" and state != "fail":
                    state = "skip"
            tests[f"{cls}::{name}"] = state
    return evidence(tests, errored or not seen, why)


def parse_node(paths):
    ev = parse_junit(paths)
    files = [t for t, v in ev["tests"].items() if v == "fail" and re.search(r"\.[cm]?[jt]sx?$", t)]
    for t in files:
        del ev["tests"][t]
    ev["errored"] = ev["errored"] or bool(files)
    return ev


def parse_js_json(path):
    try:
        d = json.load(open(path))
    except (OSError, ValueError):
        return evidence(errored=True)
    tests, errored, why = {}, False, ""
    for f in d.get("testResults", []):
        fname = os.path.basename(f.get("name") or "")
        cases = f.get("assertionResults") or []
        if not cases and f.get("status") == "failed":
            errored = True
        if f.get("message"):
            why = why or f["message"]
        for t in cases:
            state = {"passed": "pass", "failed": "fail"}.get(t.get("status"), "skip")
            name = t.get("fullName") or " ".join((t.get("ancestorTitles") or []) + [t.get("title") or ""])
            tests[f"{fname}::{name.strip()}"] = state
            if state == "fail" and t.get("failureMessages"):
                why = why or t["failureMessages"][0]
    return evidence(tests, errored, why)


def parse_mocha(out):
    start = out.find('{\n  "stats"')
    try:
        d = json.JSONDecoder().raw_decode(out[start:])[0] if start >= 0 else None
    except ValueError:
        d = None
    if not d:
        return evidence(errored=True, why=reason("mocha", out))
    tests, why = {}, ""
    for key, state in (("passes", "pass"), ("pending", "skip"), ("failures", "fail")):
        for t in d.get(key) or []:
            tests[f"mocha::{t.get('fullTitle')}"] = state
            if state == "fail":
                why = why or (t.get("err") or {}).get("message") or ""
    return evidence(tests, False, why)


def parse_tap(out):
    tests, why = {}, ""
    for ok, name in re.findall(r"^(ok|not ok) \d+ - (.+)$", out, re.M):
        skip = re.search(r" # (SKIP|TODO)\b", name, re.I)
        tests[f"tap::{name}"] = "skip" if skip else "pass" if ok == "ok" else "fail"
    mo = re.search(r"^not ok .*(?:\n.*){0,8}", out, re.M)
    return evidence(tests, not tests, mo.group(0) if mo else "" if tests else reason("ava", out))


RUST = re.compile(r"^test (.+?)(?: - should panic)? \.\.\. (ok|FAILED|ignored)", re.M)


def parse_cargo(out):
    tests, target = {}, ""
    for line in out.splitlines():
        mo = re.match(r"\s+Running (?:unittests )?(\S+)", line)
        if mo:
            target = mo.group(1)
        mo = RUST.match(line)
        if mo:
            tests[f"{target}::{mo.group(1)}"] = {"ok": "pass", "FAILED": "fail"}.get(mo.group(2), "skip")
    err = re.search(r"^error(?:\[E\d+\])?: .*(?:\n.*){0,3}", out, re.M)
    failed = any(v == "fail" for v in tests.values())
    return evidence(tests, bool(err) and not failed, err.group(0) if err else "")


def parse_minitest(out):
    tests = {}
    for cls, name, mark in re.findall(r"^(\S+)#(test_.+?) = [\d.]+ s = ([.FES])", out, re.M):
        tests[f"{cls}#{name}"] = {".": "pass", "S": "skip"}.get(mark, "fail")
    return evidence(tests, not tests, "" if tests else reason("minitest", out))


def junit_beside(r, dest):
    """Reports that a project's own Minitest reporters write, which replace the lines on the terminal."""
    return glob.glob(os.path.join(glob.escape(os.path.join(dest, r.cwd)), "test", "reports", "*.xml"))


def parse_playwright(path):
    try:
        d = json.load(open(path))
    except (OSError, ValueError):
        return evidence(errored=True)
    tests, why = {}, " ".join(e.get("message") or "" for e in d.get("errors") or [])

    def walk(suite, above):
        nonlocal why
        for s in suite.get("specs") or []:
            runs = [x for t in s.get("tests") or [] for x in t.get("results") or []]
            state = "skip" if not runs or runs[-1].get("status") == "skipped" else "pass" if s.get("ok") else "fail"
            tests["::".join(above + [s.get("title") or ""])] = state
            if state == "fail" and not why:
                why = (runs[-1].get("error") or {}).get("message") or ""
        for s in suite.get("suites") or []:
            walk(s, above + [s.get("title") or ""])
    for s in d.get("suites") or []:
        walk(s, [s.get("title") or ""])
    return evidence(tests, not tests, why)


def parse_rspec(path):
    try:
        d = json.load(open(path))
    except (OSError, ValueError):
        return evidence(errored=True)
    tests, why = {}, ""
    for t in d.get("examples") or []:
        state = {"passed": "pass", "failed": "fail"}.get(t.get("status"), "skip")
        tests[f"{t.get('file_path')}::{t.get('full_description')}"] = state
        if state == "fail":
            why = why or (t.get("exception") or {}).get("message") or ""
    errored = (d.get("summary") or {}).get("errors_outside_of_examples_count", 0) > 0
    return evidence(tests, errored, why or " ".join(d.get("messages") or []))


def parse_trx(paths):
    tests, why, seen = {}, "", False
    for path in paths:
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            continue
        seen = True
        cls = {}
        for node in root.iter():
            if node.tag.endswith("}UnitTest"):
                for m in node.iter():
                    if m.tag.endswith("}TestMethod"):
                        cls[node.get("id")] = m.get("className") or ""
        for node in root.iter():
            if node.tag.endswith("}UnitTestResult"):
                state = {"Passed": "pass", "Failed": "fail"}.get(node.get("outcome"), "skip")
                tests[f"{cls.get(node.get('testId'), '')}::{node.get('testName')}"] = state
                if state == "fail" and not why:
                    why = next((m.text or "" for m in node.iter() if m.tag.endswith("}Message")), "")
    return evidence(tests, not seen, why)


# ---- Go -----------------------------------------------------------------------------------

def setup_go(dest, tests, cache):
    """Go repos can hold several modules (agentfield keeps its SDK in sdk/go), so the module is
    the nearest go.mod above the test file, not whatever sits at the repository root."""
    env = {"GOMODCACHE": cache, "GOCACHE": cache + "-build", "CGO_ENABLED": "1"}
    if nearest(dest, os.path.dirname(tests[0]), ["go.work"]) is None:
        env["GOFLAGS"] = "-mod=mod"
    mod = nearest(dest, os.path.dirname(tests[0]), ["go.mod"])
    if mod is None:
        return False, "no go.mod at or above the test file", None
    pkgs = []
    for t in tests:
        d = os.path.dirname(t)
        if nearest(dest, d, ["go.mod"]) == mod:
            rel = os.path.relpath(d or ".", mod or ".")
            pkgs.append("." if rel == "." else "./" + rel)
    # `replace x => ../x` points at a sibling checkout of the author's machine; the version that
    # go.mod requires is published
    for name, path in re.findall(r"^\s*(?:replace\s+)?(\S+)(?:\s+v\S+)?\s+=>\s+(\.\S+)", read(os.path.join(dest, mod, "go.mod")), re.M):
        if not os.path.exists(os.path.join(dest, mod, path)):
            run(["go", "mod", "edit", f"-dropreplace={name}"], cwd=os.path.join(dest, mod), env=env)
    rc, out = run(["go", "mod", "download"], cwd=os.path.join(dest, mod), timeout=SETUP_T, env=env)
    argv = ["go", "test", "-count=1", "-json", "-timeout", "600s"] + sorted(set(pkgs))
    return rc == 0, out[-900:], Runner("go test", argv, env, cwd=mod)


# ---- Python -------------------------------------------------------------------------------

# Test dependencies a project may use without declaring them where uv looks (poetry groups,
# requirements files). Healing installs a missing module from PyPI, which is a supply-chain
# risk if the name comes from untrusted code: an import of a private or invented module name
# would install whatever a stranger registered under it. So only well-known libraries are ever
# installed this way, by an explicit list, and the record says which were.
HEALABLE = {
    "fakeredis": "fakeredis", "sqlalchemy": "sqlalchemy", "requests_mock": "requests-mock",
    "responses": "responses", "respx": "respx", "httpx": "httpx", "freezegun": "freezegun",
    "faker": "faker", "hypothesis": "hypothesis", "pytest_mock": "pytest-mock", "mock": "mock",
    "aiohttp": "aiohttp", "anyio": "anyio", "trio": "trio", "numpy": "numpy", "pandas": "pandas",
    "pydantic": "pydantic", "yaml": "PyYAML", "dotenv": "python-dotenv", "PIL": "Pillow",
    "bs4": "beautifulsoup4", "redis": "redis", "psycopg2": "psycopg2-binary",
    "pymongo": "pymongo", "boto3": "boto3", "moto": "moto", "docker": "docker",
    "jinja2": "jinja2", "tomli": "tomli", "dateutil": "python-dateutil", "pytz": "pytz",
    "attr": "attrs", "orjson": "orjson", "websockets": "websockets", "uvicorn": "uvicorn",
    "fastapi": "fastapi", "starlette": "starlette", "flask": "flask", "jwt": "PyJWT",
    "tenacity": "tenacity", "tiktoken": "tiktoken", "openai": "openai", "anthropic": "anthropic",
    "pytest_asyncio": "pytest-asyncio", "pytest_httpx": "pytest-httpx", "vcr": "vcrpy",
    "aioresponses": "aioresponses", "scipy": "scipy", "tqdm": "tqdm", "httpcore": "httpcore",
    "h11": "h11", "sniffio": "sniffio", "certifi": "certifi", "idna": "idna",
    "jsonschema": "jsonschema", "markupsafe": "markupsafe", "werkzeug": "werkzeug",
    "rich": "rich", "click": "click", "typer": "typer", "cachetools": "cachetools",
    "email_validator": "email-validator", "devpi_process": "devpi-process", "polars": "polars",
    "pyarrow": "pyarrow", "syrupy": "syrupy", "pytest_snapshot": "pytest-snapshot",
    "inline_snapshot": "inline-snapshot", "dirty_equals": "dirty-equals", "time_machine": "time-machine",
    "testcontainers": "testcontainers", "multipart": "python-multipart", "aiosqlite": "aiosqlite",
    "asyncpg": "asyncpg", "psycopg": "psycopg[binary]", "alembic": "alembic", "celery": "celery",
    "django": "django", "requests": "requests", "lxml": "lxml", "langchain_core": "langchain-core",
    "opentelemetry": "opentelemetry-sdk", "cryptography": "cryptography", "passlib": "passlib",
    "pyfakefs": "pyfakefs", "pytest_subprocess": "pytest-subprocess", "pytest_lazyfixture": "pytest-lazy-fixture",
    "requests_toolbelt": "requests-toolbelt", "parameterized": "parameterized", "ddt": "ddt",
    "regex": "regex", "chromadb": "chromadb", "weaviate": "weaviate-client", "qdrant_client": "qdrant-client",
    "pinecone": "pinecone", "pymilvus": "pymilvus", "elasticsearch": "elasticsearch", "opensearchpy": "opensearch-py",
    "pydantic_settings": "pydantic-settings", "mcp": "mcp", "neo4j": "neo4j", "pypdf": "pypdf", "nltk": "nltk",
    "structlog": "structlog", "pytest_deepassert": "pytest-deepassert", "datasets": "datasets", "greenlet": "greenlet",
    "prometheus_client": "prometheus-client", "loguru": "loguru", "networkx": "networkx", "litellm": "litellm",
}
SAID_MISSING = re.compile(r"No module named '([A-Za-z0-9_]+)|\b(email)-validator is not installed|'(greenlet)' library is installed")
PLUGINS = ["pytest", "pytest-asyncio", "pytest-xdist", "pytest-cov", "pytest-rerunfailures",
           "pytest-mock", "pytest-timeout"]


REQUIREMENTS = ["*requirements*.txt", "requirements/*.txt", "src/requirements*.txt"]


def uv_for(dest, pkg, cache):
    """The uv a project insists on, if it pins one (`required-version`). uv refuses to run under
    another version, so a matching one is installed once into the shared cache."""
    pin = None
    for base in (os.path.join(dest, pkg), dest):
        for name in ("uv.toml", "pyproject.toml"):
            mo = re.search(r'^\s*required-version\s*=\s*"([^"]+)"', read(os.path.join(base, name)), re.M)
            pin = pin or (mo and mo.group(1))
    if not pin:
        return "uv"
    spec = "uv" + re.sub(r"\s+", "", pin if pin[0] in "=<>~!" else "==" + pin)
    venv = os.path.join(cache, "uv-" + hashlib.sha1(spec.encode()).hexdigest()[:10])
    binp = os.path.join(venv, "bin", "uv")
    with locked(venv):
        if not os.path.exists(binp):
            run(["python3", "-m", "venv", venv], timeout=120)
            run([os.path.join(venv, "bin", "pip"), "install", "-q", spec], timeout=300)
    return binp if os.path.exists(binp) else "uv"


def poetry_dev(pyproject):
    """Names in poetry's own dependency groups, which `uv sync` does not read."""
    try:
        import tomllib
        tool = tomllib.loads(read(pyproject)).get("tool", {}).get("poetry", {})
    except (ImportError, ValueError):
        return []
    names = dict(tool.get("dev-dependencies") or {})
    for g in (tool.get("group") or {}).values():
        names.update(g.get("dependencies") or {})
    return [n for n, v in names.items()
            if n != "python" and not (isinstance(v, dict) and ("path" in v or "git" in v))]


def python_for(pkg_abs):
    """The Python to use: 3.12, or the nearest one the project's own bounds allow."""
    mo = re.search(r'^\s*(?:requires-python|python)\s*=\s*"([^"]+)"', read(os.path.join(pkg_abs, "pyproject.toml")), re.M)
    spec = mo.group(1) if mo else ""
    low = max([int(v) for v in re.findall(r"(?:>=|~=|==|\^)\s*3\.(\d+)", spec)] or [0])
    top = min([int(v) - 1 for v in re.findall(r"<\s*3\.(\d+)", spec)] + [int(v) for v in re.findall(r"==\s*3\.(\d+)", spec)] or [99])
    return f"3.{max(low, min(top, 12))}"


def poetry_lock(pkg_abs, dest):
    """For a project locked with poetry: (constraints file with the locked versions, its extras).
    uv does not read that lock, and the newest release of everything is not what the project ran."""
    lock = read(os.path.join(pkg_abs, "poetry.lock"))
    if not lock or os.path.exists(os.path.join(pkg_abs, "uv.lock")):
        return None, []
    pins = re.findall(r'^\[\[package\]\]\nname = "([^"]+)"\nversion = "([^"]+)"', lock, re.M)
    path = os.path.join(dest, ".bench-constraints.txt")
    names = [n for n, _ in pins]
    with open(path, "w") as f:
        f.writelines(f"{n}=={v}\n" for n, v in pins if names.count(n) == 1)
    try:
        import tomllib
        conf = tomllib.loads(read(os.path.join(pkg_abs, "pyproject.toml")))
    except (ImportError, ValueError):
        return path, []
    extras = {**((conf.get("tool") or {}).get("poetry") or {}).get("extras", {}),
              **(conf.get("project") or {}).get("optional-dependencies", {})}
    return path, sorted(extras)


def setup_python(dest, tests, cache, package=None, asof=None):
    """`uv sync` from the package that owns the test, from the most complete install to the
    barest; then the pip-style install; then plain requirements files for projects that are not
    packages at all. Dev requirements declared outside pyproject are added on top."""
    first = tests[0]
    pkg = nearest(dest, os.path.dirname(first), ["pyproject.toml", "setup.py", "setup.cfg"])
    req_dir = nearest(dest, os.path.dirname(first), REQUIREMENTS)
    bare = pkg is None and req_dir is None and package is None
    if bare:  # plain scripts: pytest and the standard library may be all they need
        pkg = req_dir = ""
    # a deeper requirements file means a separate project, unless it only serves the tests
    if pkg is None or (req_dir is not None and len(req_dir) > len(pkg)
                       and not re.search(r"(^|/)tests?(/|$)", os.path.relpath(req_dir, pkg or "."))):
        pkg = req_dir
    if package is not None:
        pkg = req_dir = package
    pkg_abs = os.path.join(dest, pkg)
    uv = uv_for(dest, pkg, cache)
    venv = os.path.join(dest, ".venv")
    py = venv + "/bin/python"
    env = {"UV_CACHE_DIR": cache, "UV_LINK_MODE": "hardlink", "UV_PROJECT_ENVIRONMENT": venv,
           "UV_TORCH_BACKEND": "cpu"}
    logs, synced, path, version = [], False, [], python_for(pkg_abs)
    # A version computed from git tags comes out as 0.1.dev on a shallow clone, and then a
    # dependency that needs a recent release of this same package cannot be satisfied.
    if re.search(r"setuptools[_-]scm|hatch-vcs|versioningit|dynamic-versioning",
                 read(os.path.join(pkg_abs, "pyproject.toml")) + read(os.path.join(pkg_abs, "setup.py"))):
        env.update(SETUPTOOLS_SCM_PRETEND_VERSION="999.0.0", UV_DYNAMIC_VERSIONING_BYPASS="999.0.0")

    # Without a lock, "the newest of everything" is not what the project ran either: take
    # dependencies as they were when the pull request was merged.
    if asof and nearest(dest, pkg, ["uv.lock"]) is None:
        env["UV_EXCLUDE_NEWER"] = asof
    constraints, extras = poetry_lock(pkg_abs, dest)
    if constraints:
        env["UV_CONSTRAINT"] = constraints
    elif re.search(r"^\[project\]", read(os.path.join(pkg_abs, "pyproject.toml")), re.M):
        # (without that table `uv sync` succeeds and installs nothing: setup.py declares the package)
        full = ["--all-extras", "--all-groups"]
        for extra in (full + ["--python", version], full, ["--all-groups"], [],
                      ["--all-groups", "--no-install-project"]):
            rc, out = run([uv, "sync"] + extra, cwd=pkg_abs, timeout=SETUP_T, env=env)
            logs.append(out[-500:])
            if rc == 0:
                synced = True
                if "--no-install-project" in extra:
                    path = [pkg_abs, os.path.join(pkg_abs, "src")]
                break
    if not synced:
        shutil.rmtree(venv, ignore_errors=True)
        run([uv, "venv", "-q", "--python", version, venv], cwd=dest, timeout=300, env=env)
        if any(os.path.exists(os.path.join(pkg_abs, f)) for f in ("pyproject.toml", "setup.py", "setup.cfg")):
            for spec in ([f".[{','.join(extras)}]"] if extras else []) + [".[dev,test]", ".[dev]", ".[test]", "."]:
                rc, out = run([uv, "pip", "install", "-q", "-e", spec, "--python", py],
                              cwd=pkg_abs, timeout=SETUP_T, env=env)
                logs.append(out[-500:])
                if rc == 0:
                    synced = True
                    break
    # requirements files: all of them when they are the only declaration, the dev/test ones otherwise
    reqs = sorted(p for g in REQUIREMENTS + ["tests/*requirements*.txt"] for p in glob.glob(os.path.join(glob.escape(os.path.join(dest, req_dir or "")), g)))
    if synced and nearest(dest, pkg, ["uv.lock", "poetry.lock"]) is not None:
        reqs = [r for r in reqs if re.search(r"dev|test", os.path.basename(r))]
    _, origin = run(["git", "remote", "get-url", "origin"], cwd=dest)
    for r in reqs[:6]:
        # a requirement on this same repository means this checkout, not today's main branch
        text = read(r)
        local = re.sub(rf"git\+{re.escape(origin.strip())}(?:\.git)?(?:@[^#\s]+)?#subdirectory=([\w./-]+)",
                       lambda m: "file://" + os.path.join(dest, m.group(1)), text)
        if local != text:
            open(r, "w").write(local)
        rc, out = run([uv, "pip", "install", "-q", "--python", py, "-r", r],
                      cwd=os.path.dirname(r), timeout=SETUP_T, env=env)
        if rc != 0 and "Distribution not found at" in out:  # paths written from the top of the repository
            rc, out = run([uv, "pip", "install", "-q", "--python", py, "-r", r], cwd=dest, timeout=SETUP_T, env=env)
        logs.append(out[-300:])
        if rc == 0 and not synced:
            synced = True
            path = [pkg_abs, os.path.join(pkg_abs, "src"), dest]
    if bare and not synced:
        synced, path = True, [dest]
    if not synced and env.pop("UV_EXCLUDE_NEWER", None):
        # some indexes give no upload dates, and uv then finds nothing in them
        return setup_python(dest, tests, cache, package)
    if not synced:
        return False, "\n".join(logs)[-900:], None
    dev = poetry_dev(os.path.join(pkg_abs, "pyproject.toml"))
    if dev:
        run([uv, "pip", "install", "-q", "--python", py] + dev, cwd=pkg_abs, timeout=900, env=env)
    run([uv, "pip", "install", "-q", "--python", py] + PLUGINS, cwd=pkg_abs, timeout=600, env=env)
    if path:
        env["PYTHONPATH"] = os.pathsep.join(path)
    out = os.path.join(dest, ".bench-junit.xml")
    argv = [py, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={out}"]
    argv += [os.path.relpath(t, pkg or ".") for t in tests]
    return True, "\n".join(logs)[-300:], Runner("pytest", argv, env, cwd=pkg, out=out, venv=venv)


def run_pytest(r, dest):
    """pytest once, dropping `addopts` it does not know and healing well-known missing modules."""
    healed, argv = [], list(r.argv)
    while True:
        if os.path.exists(r.out):
            os.remove(r.out)
        rc, out = run(argv, cwd=os.path.join(dest, r.cwd), timeout=TEST_T, env=r.env)
        if rc == 124:
            return rc, None, out
        if "INTERNALERROR" in out and "asyncio" in out and "no:asyncio" not in argv:
            argv[3:3] = ["-p", "no:asyncio"]  # our plugin, in a project that turns its warnings into errors
            continue
        if "unrecognized arguments" in out and "-o" not in argv:
            argv[3:3] = ["-o", "addopts="]
            continue
        if "ImportPathMismatchError" in out and "--import-mode=importlib" not in argv:
            argv[3:3] = ["--import-mode=importlib"]  # two `tests` packages in one repository
            continue
        ev = parse_junit([r.out])
        if "pass" in ev["tests"].values() or rc == 0 or len(healed) >= 8:
            break
        # a setting the project reads from the environment before any test can start
        unset = re.search(r"^(?:E +KeyError: '|\S*ImproperlyConfigured: Set the |E .*Set the )([A-Z][A-Z0-9_]{3,})\b", out, re.M)
        if unset and unset.group(1) not in r.env and ("while loading conftest" in out or not ev["tests"]):
            r.env[unset.group(1)] = "postgresql://postgres:bench@127.0.0.1:5432/postgres" \
                if re.search(r"DATABASE|POSTGRES|DB_UR[IL]", unset.group(1)) else "bench-" + "0" * 40
            healed.append("$" + unset.group(1))
            continue
        mo = SAID_MISSING.search(out + " " + ev["why"])
        top = (mo.group(1) or mo.group(3) or "email_validator") if mo else None
        if top not in HEALABLE or top in healed:
            break
        run(["uv", "pip", "install", "-q", "--python", r.venv + "/bin/python", HEALABLE[top]],
            timeout=300, env=r.env)
        healed.append(top)
    r.argv = argv
    if healed:
        ev["healed"] = healed
    if not ev["why"]:
        ev["why"] = " ".join(reason("pytest", out).split())
    return rc, ev, out[-900:]


# ---- Node ---------------------------------------------------------------------------------

LOCKS = ["pnpm-lock.yaml", "yarn.lock", "package-lock.json", "bun.lock", "bun.lockb", "npm-shrinkwrap.json"]


def package_json(path):
    try:
        d = json.loads(read(os.path.join(path, "package.json")) or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def node_tool(cache, name, version):
    """An npm command-line tool at one version, installed once. `npx` would do it on demand, but the
    parallel workers share its cache and break each other's install."""
    home = os.path.join(cache, f"tool-{name}-{version}")
    binp = os.path.join(home, "node_modules", ".bin", name)
    os.makedirs(home, exist_ok=True)
    with locked(home):
        if not os.path.exists(binp):
            run(["npm", "install", "--no-audit", "--no-fund", "--prefix", home, f"{name}@{version}"],
                cwd=home, timeout=300)
    return binp


def pnpm_bin(root, cache):
    """pnpm itself, or the exact version a project pins, which pnpm enforces."""
    pj = package_json(root)
    pin = (pj.get("engines") or {}).get("pnpm") or ""
    mo = re.match(r"pnpm@(\d[\d.]*)", pj.get("packageManager") or "")
    pin = re.sub(r"([<>=])\s+", r"\1", mo.group(1) if mo else pin)
    if re.fullmatch(r"\d+\.\d+\.\d+", pin):
        return [node_tool(cache, "pnpm", pin)]
    majors = [int(v) for v in re.findall(r"(?:[\^~]|(?<![\d.<>=]))(\d+)(?:\.[\dx*]+)*", pin)]
    return [node_tool(cache, "pnpm", str(max(majors)))] if majors else ["pnpm"]


# Web Test Runner with the project's own config, on these files, and its results written as jest does
WTR = """import { writeFileSync } from 'node:fs';
import * as own from %(conf)s;
const base = { ...own.default };
delete base.groups;
const walk = (suite, above, out) => {
  for (const t of suite.tests || []) out.push({
    fullName: [...above, t.name].join(' '),
    status: t.skipped ? 'pending' : t.passed ? 'passed' : 'failed',
    failureMessages: t.error ? [String(t.error.message || t.error)] : [],
  });
  for (const s of suite.suites || []) walk(s, [...above, s.name], out);
  return out;
};
const reporter = {
  stop({ sessions }) {
    writeFileSync(%(out)s, JSON.stringify({ testResults: [...sessions].map((s) => ({
      name: s.testFile, status: s.passed ? 'passed' : 'failed',
      message: (s.errors || []).map((e) => e.message || String(e)).join(' | '),
      assertionResults: s.testResults ? walk(s.testResults, [], []) : [],
    })) }));
  },
};
export default { ...base, files: %(files)s, reporters: [reporter], coverage: false, watch: false };
"""


def newer_node(root_abs):
    """The bin directory of a newer Node, when the project asks for one that this machine also has."""
    said = " ".join([read(os.path.join(root_abs, ".nvmrc")), read(os.path.join(root_abs, ".node-version"))])
    said = said if said.strip() else str((package_json(root_abs).get("engines") or {}).get("node") or "")
    wanted = min([int(v) for v in re.findall(r"(?<![\d.])(\d+)(?:\.[\dx*]+)*", said)] or [0])
    here = re.match(r"v(\d+)", run(["node", "--version"], timeout=30)[1])
    if not here or wanted <= int(here.group(1)):
        return None
    found = glob.glob(f"/opt/hostedtoolcache/node/{wanted}.*/x64/bin")
    return sorted(found)[-1] if found else None


def mocha_options(scripts):
    """(flags, environment) that the project's own mocha script needs to load its tests."""
    own = next((s for s in scripts.values() if re.search(r"(^|\s)mocha\s", str(s))), "")
    before, _, after = own.partition("mocha ")
    flags = [w.strip("'\"") for f in re.findall(r"(?:^|\s)(-r|--require|--import|--loader)[ =](\S+)", after) for w in f]
    return flags, dict(re.findall(r"(?:^|\s)([A-Z][A-Z0-9_]*)=([^\s'\"$]+)(?=\s)", before))


def setup_node(dest, tests, cache):
    first = tests[0]
    root = nearest(dest, os.path.dirname(first), LOCKS)
    if root is None:
        root = nearest(dest, os.path.dirname(first), ["package.json"])
        if root and package_json(dest).get("workspaces"):
            root = ""  # a workspace whose lock file is not kept in the repository
    if root is None:
        return False, "no package.json at or above the test file", None
    root_abs = os.path.join(dest, root)
    env = {"npm_config_cache": cache, "CI": "1", "HUSKY": "0", "npm_config_engine_strict": "false",
           "npm_config_store_dir": os.path.join(cache, "pnpm-store"), "npm_config_yes": "true",
           "YARN_CACHE_FOLDER": os.path.join(cache, f"yarn-{os.getpid()}"), "YARN_ENABLE_SCRIPTS": "0",
           "YARN_ENABLE_IMMUTABLE_INSTALLS": "false", "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
           "COREPACK_ENABLE_STRICT": "0", "BUN_INSTALL_CACHE_DIR": os.path.join(cache, "bun"),
           "NX_NO_CLOUD": "true", "TURBO_TELEMETRY_DISABLED": "1"}
    newer = newer_node(root_abs)
    if newer:
        env["PATH"] = newer + os.pathsep + os.environ["PATH"]
    has = lambda n: os.path.exists(os.path.join(root_abs, n))
    pm = package_json(root_abs).get("packageManager") or ""
    build = ["npm", "run", "build"]
    if has("pnpm-lock.yaml"):
        pnpm = pnpm_bin(root_abs, cache)
        mgr = pnpm + ["install", "--ignore-scripts", "--no-frozen-lockfile", "--reporter=append-only",
                      "--store-dir", os.path.join(cache, "pnpm-store")]
        build = pnpm + ["run", "build"]
    elif re.match(r"yarn@[2-9]", pm) and not has("package-lock.json") or has("yarn.lock") and has(".yarnrc.yml"):
        mgr, build = ["corepack", "yarn", "install"], ["corepack", "yarn", "build"]
    elif has("yarn.lock"):
        yarn = node_tool(cache, "yarn", "1.22.22")
        mgr = [yarn, "install", "--ignore-scripts", "--ignore-engines"]
        build = [yarn, "build"]
    elif has("bun.lock") or has("bun.lockb"):
        mgr, build = ["bun", "install", "--ignore-scripts"], ["bun", "run", "build"]
    else:
        mgr = ["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund", "--legacy-peer-deps"]
    rc, out = run(mgr, cwd=root_abs, timeout=SETUP_T, env=env)
    if rc != 0:
        return False, out[-1500:], None

    peers = [a for a in mgr if a != "--legacy-peer-deps"] if mgr[0] == "npm" else []
    # The runner belongs to the package that owns the test, which in a monorepo is not the root.
    text = read(os.path.join(dest, first))
    kind, pkgdir = None, os.path.dirname(first)
    if re.search(r"""from ['"]@playwright/test['"]""", text):
        kind, pkgdir = "playwright", nearest(dest, pkgdir, ["playwright.config.*"])
        if pkgdir is None:
            return False, "unsupported test runner; Playwright without a config", None
        env["PLAYWRIGHT_JSON_OUTPUT_NAME"] = os.path.join(dest, ".bench-result")
    elif "bun:test" in text:
        kind, pkgdir = "bun", nearest(dest, pkgdir, ["package.json"]) or ""
    elif re.search(r"""['"]node:test['"]""", text):
        kind, pkgdir = "node", nearest(dest, pkgdir, ["package.json"]) or ""
    while kind is None:
        d = os.path.join(dest, pkgdir)
        pj = read(os.path.join(d, "package.json"))
        cfgs = " ".join(os.path.basename(p) for p in glob.glob(os.path.join(glob.escape(d), "*.config.*")))
        script = str((package_json(d).get("scripts") or {}).get("test") or "")
        cra = re.search(r"\b(react-scripts|react-app-rewired|craco) test\b", script)
        if cra:
            kind = "jest"
        elif "stencil test" in script:
            kind = "stencil"
        elif "vitest" in pj or "vitest.config" in cfgs:
            kind = "vitest"
        elif "jest" in pj or "jest.config" in cfgs:
            kind = "jest"
        elif "@web/test-runner" in pj and "web-test-runner.config" in cfgs:
            kind = "wtr"
        elif "bun test" in script:
            kind = "bun"
        elif "mocha" in pj:
            kind = "mocha"
        elif '"ava"' in pj:
            kind = "ava"
        elif pkgdir == root or not pkgdir:
            return False, f"unsupported test runner; scripts.test = {script!r}", None
        else:
            pkgdir = os.path.dirname(pkgdir)
    # a hoisted runner still has to find what only the package installed
    env["NODE_PATH"] = os.path.join(dest, pkgdir, "node_modules")
    rel = [os.path.relpath(t, pkgdir or ".") for t in tests]
    res = os.path.join(dest, ".bench-result")
    jest = ["npx", "-y", cra.group(1), "test", "--watchAll=false"] if kind == "jest" and cra else ["npx", "-y", "jest"]
    ts = any(t.endswith(("ts", "tsx")) for t in tests)
    argv = {
        "vitest": ["npx", "-y", "vitest", "run", "--reporter=json", f"--outputFile={res}"],
        "jest": jest + ["--json", f"--outputFile={res}", "--coverage=false", "--runTestsByPath"],
        "bun": ["bun", "test", "--reporter=junit", f"--reporter-outfile={res}"],
        "node": (["npx", "-y", "tsx"] if ts else ["node"])
                + ["--test", "--test-reporter=junit", f"--test-reporter-destination={res}"],
        "mocha": ["npx", "-y", "mocha", "--reporter", "json", "--exit"],
        "ava": ["npx", "-y", "ava", "--tap"],
        "playwright": ["npx", "-y", "playwright", "test", "--reporter=json", "--project=chromium"],
        "wtr": ["npx", "-y", "web-test-runner", "--config", ".bench-wtr.mjs"],
        "stencil": ["npm", "run", "test", "--", "--json", f"--outputFile={res}", "--"],
    }[kind] + (["./" + p for p in rel] if kind == "bun" else [] if kind == "wtr" else rel)
    if kind == "wtr":
        web = [p for p in rel if not p.endswith(".ts") or not re.search(r"(^|/)types/", p)]
        if not web:
            return False, "unsupported test runner; type declarations only", None
        conf = next(c for c in cfgs.split() if c.startswith("web-test-runner.config"))
        with open(os.path.join(dest, pkgdir, ".bench-wtr.mjs"), "w") as f:
            f.write(WTR % dict(conf=json.dumps("./" + conf), files=json.dumps(web), out=json.dumps(res)))
    if kind == "mocha":
        flags, more = mocha_options(package_json(os.path.join(dest, pkgdir)).get("scripts") or {})
        if ts and not flags and '"tsx"' in read(os.path.join(dest, pkgdir, "package.json")):
            more["NODE_OPTIONS"] = "--import tsx"
        argv[3:3] = flags
        env.update(more)
    # Builds, cheapest first. The package that owns the test needs its workspace dependencies
    # built, not the whole monorepo; the root build is the fallback.
    builds = []
    name = package_json(os.path.join(dest, nearest(dest, os.path.dirname(first), ["package.json"]) or "")).get("name")
    if name and has("pnpm-lock.yaml"):
        builds.append((root, pnpm_bin(root_abs, cache) + ["--filter", f"{name}^...", "run", "build"]))
        builds.append((root, pnpm_bin(root_abs, cache) + ["--filter", name, "run", "build"]))
    if name and mgr[0] == "corepack" and package_json(root_abs).get("workspaces"):
        builds.append((root, ["corepack", "yarn", "workspaces", "foreach", "-Rt", "--from", name, "run", "build"]))
    if "build" in (package_json(root_abs).get("scripts") or {}):
        builds.append((root, build))
    if not has("pnpm-lock.yaml") and package_json(root_abs).get("workspaces") and build[0] == "npm":
        builds.append((root, ["npm", "run", "build", "--workspaces", "--if-present"]))
    return True, out[-300:], Runner(kind, argv, env, cwd=pkgdir, builds=builds, out=res,
                                    peers=[root, peers] if peers else [])


# ---- Rust, Ruby, C#, JVM, PHP, Elixir -----------------------------------------------------

def setup_rust(dest, tests, cache):
    crate = nearest(dest, os.path.dirname(tests[0]), ["Cargo.toml"])
    if crate is None:
        return False, "no Cargo.toml above the test file", None
    env = {"CARGO_HOME": cache, "CARGO_TERM_COLOR": "never", "CARGO_INCREMENTAL": "0",
           "CARGO_PROFILE_DEV_DEBUG": "0", "CARGO_PROFILE_TEST_DEBUG": "0",
           "CARGO_TARGET_DIR": os.path.join(dest, "target-bench")}
    rc, out = run(["cargo", "fetch"], cwd=os.path.join(dest, crate), timeout=SETUP_T, env=env)
    if rc != 0:
        return False, out[-900:], None
    argv = ["cargo", "test", "--no-fail-fast"]
    names = [os.path.relpath(t, crate or ".") for t in tests]
    direct = [os.path.splitext(os.path.basename(n))[0] for n in names if re.fullmatch(r"tests/[^/]+\.rs", n)]
    if direct and len(direct) == len(names):
        for d in direct:
            argv += ["--test", d]
    # Compile once with the long limit, so that the timed test run only has to link and run.
    run(argv + ["--no-run"], cwd=os.path.join(dest, crate), timeout=1800, env=env)
    return True, "", Runner("cargo test", argv, env, cwd=crate)


def rails_adapter(conf, lock):
    """The server a database.yml wants. When it names more than one, the first adapter that it sets and
    whose gem the app has."""
    gems = {"postgresql": "pg", "mysql2": "mysql2", "trilogy": "trilogy"}
    has = lambda s: not lock or re.search(rf"^ +{gems[s]} \(", lock, re.M)
    named = [a for a in re.findall(r"adapter:.*?(postgresql|mysql2|trilogy)", conf) if has(a)]
    return next(iter(named + [s for s in gems if s[:8] in conf and has(s)]), "")


def rails_database(app, env):
    """Load the schema of a Rails app into a database of this worker's own, on the local server its
    config/database.yml asks for (see ci_toolchains.sh), or into its SQLite file."""
    path = os.path.join(app, "config", "database.yml")
    samples = glob.glob(glob.escape(path) + ".*") + glob.glob(os.path.join(glob.escape(app), "config", "database.*.yml"))
    if not os.path.exists(path) and samples:
        shutil.copy(sorted(samples)[0], path)
    scheme = rails_adapter(re.sub(r"^\s*#.*$", "", read(path), flags=re.M), read(os.path.join(app, "Gemfile.lock")))
    if scheme:
        who = "postgres:bench@127.0.0.1:5432" if scheme == "postgresql" else "root:root@127.0.0.1:3306"
        name = f"bench_w{os.getpid()}"
        env["DATABASE_URL"] = f"{scheme}://{who}/{name}"
        for sql in (f"DROP DATABASE IF EXISTS {name}", f"CREATE DATABASE {name}"):
            run(["psql", "-h", "127.0.0.1", "-U", "postgres", "-c", sql] if scheme == "postgresql" else
                ["mysql", "-h", "127.0.0.1", "-uroot", "-proot", "-e", sql], timeout=60, env={"PGPASSWORD": "bench"})
    env["DISABLE_DATABASE_ENVIRONMENT_CHECK"] = "1"
    rake = ["bundle", "exec", "rake"]
    rc, _ = run(rake + ["db:schema:load"], cwd=app, timeout=600, env=env)
    if rc != 0:
        run(rake + ["db:migrate"], cwd=app, timeout=600, env=env)


def setup_ruby(dest, tests, cache):
    root = nearest(dest, os.path.dirname(tests[0]), ["Gemfile", "*.gemspec"])
    if root is None:
        return False, "no Gemfile above the test file", None
    env = {"BUNDLE_PATH": f"{cache}/w{os.getpid()}", "BUNDLE_FROZEN": "false", "BUNDLE_JOBS": "4", "RAILS_ENV": "test",
           "RACK_ENV": "test", "BUNDLE_WITHOUT": "production:development_tools", "DISABLE_SPRING": "1", "CI": "true"}
    if not os.path.exists(os.path.join(dest, root, "Gemfile")):
        with open(os.path.join(dest, root, "Gemfile"), "w") as f:
            f.write('source "https://rubygems.org"\ngemspec\n')
    # `ruby` lines in a Gemfile refuse any other patch release; the runner has one per minor.
    for name in ("Gemfile", ".ruby-version"):
        p = os.path.join(dest, root, name)
        if name == ".ruby-version" and os.path.exists(p):
            os.remove(p)
        elif os.path.exists(p):
            text = re.sub(r"^\s*ruby\b[^\n]*$", "", read(p), flags=re.M)
            # json 3 (September 2026) breaks the Rails releases of its time; without a lock it gets in
            if not os.path.exists(os.path.join(dest, root, "Gemfile.lock")) and not re.search(r"""gem ["']json["']""", text):
                text += '\ngem "json", "< 3"\n'
            open(p, "w").write(text)
    lock = os.path.join(dest, root, "Gemfile.lock")
    if os.path.exists(lock):  # an old Bundler named there does not run on a current Ruby
        locked = re.sub(r"\nBUNDLED WITH\n.*\n?", "\n", read(lock))
        open(lock, "w").write(locked)
    rc, out = run(["bundle", "install"], cwd=os.path.join(dest, root), timeout=SETUP_T, env=env)
    if rc != 0:
        return False, out[-900:], None
    for app in (root, os.path.join(root, "test/dummy"), os.path.join(root, "spec/dummy")):
        if os.path.exists(os.path.join(dest, app, "config", "application.rb")):
            rails_database(os.path.join(dest, app), env)
            break
    rel = [os.path.relpath(t, root or ".") for t in tests]
    if all(t.endswith("_spec.rb") for t in rel):
        res = os.path.join(dest, ".bench-result")
        return True, "", Runner("rspec", ["bundle", "exec", "rspec", "--format", "json", "--out", res] + rel,
                                env, cwd=root, out=res)
    load = "; ".join(f"require File.expand_path({json.dumps('./' + r)})" for r in rel)
    argv = ["bundle", "exec", "ruby", "-Itest", "-Ilib", "-e", load, "--", "--verbose"]
    return True, "", Runner("minitest", argv, env, cwd=root)


def setup_dotnet(dest, tests, cache):
    proj_dir = nearest(dest, os.path.dirname(tests[0]), ["*.csproj"])
    if proj_dir is None:
        return False, "no .csproj above the test file", None
    proj = os.path.basename(glob.glob(os.path.join(glob.escape(os.path.join(dest, proj_dir)), "*.csproj"))[0])
    env = {"NUGET_PACKAGES": cache, "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1",
           "DOTNET_ROLL_FORWARD": "Major", "TreatWarningsAsErrors": "false", "NuGetAudit": "false",
           "RunAnalyzers": "false", "NO_MOBILE": "true"}
    # global.json pins one SDK build; any newer one builds these projects. The rest of the file
    # (msbuild-sdks) says where the project's own build tools come from, and stays.
    gj = os.path.join(dest, nearest(dest, proj_dir, ["global.json"]) or "", "global.json")
    if os.path.exists(gj):
        try:
            conf = json.loads(re.sub(r"^\s*//.*$", "", read(gj), flags=re.M))
        except ValueError:
            conf = {}
        conf = {k: v for k, v in conf.items() if k not in ("sdk", "tools")}
        os.remove(gj)
        if conf:
            json.dump(conf, open(gj, "w"))
    text = read(os.path.join(dest, proj_dir, proj))
    frameworks = re.findall(r"net(\d+)\.0\b", " ".join(re.findall(r"<TargetFrameworks?>(.*?)<", text, re.S)))
    fw = ["-f", f"net{max(map(int, frameworks))}.0"] if frameworks else []
    rc, out = run(["dotnet", "restore", proj], cwd=os.path.join(dest, proj_dir), timeout=SETUP_T, env=env)
    if rc != 0:
        return False, out[-900:], None
    classes = set()
    for t in tests:
        classes |= set(re.findall(r"\bclass\s+(\w+)", read(os.path.join(dest, t))))
    flt = "|".join(f"FullyQualifiedName~{c}" for c in sorted(classes)[:12])
    res = os.path.join(dest, ".bench-trx")
    argv = ["dotnet", "test", proj, "--logger", "trx", "--results-directory", res] + fw
    argv += ["--filter", flt] if flt else []
    return True, "", Runner("dotnet test", argv, env, cwd=proj_dir, out=res + "/*.trx")


def setup_jvm(dest, tests, cache):
    first = tests[0]
    mod = nearest(dest, os.path.dirname(first), ["pom.xml", "build.gradle", "build.gradle.kts"])
    if mod is None:
        return False, "no pom.xml or build.gradle above the test file", None
    names = sorted({os.path.splitext(os.path.basename(t))[0] for t in tests})
    names = [n for n in names if re.search(r"Tests?$|TestCase$|IT$|Spec$|^Test", n)] or names
    if os.path.exists(os.path.join(dest, mod, "pom.xml")):
        root = mod
        while root and os.path.exists(os.path.join(dest, os.path.dirname(root), "pom.xml")):
            root = os.path.dirname(root)
        wrap = os.path.join(dest, root, "mvnw")
        mvn = ["sh", wrap] if os.path.exists(wrap) else ["mvn"]
        argv = mvn + ["-B", "-ntp", f"-Dmaven.repo.local={cache}/m2-{os.getpid()}", "test", "-Dtest=" + ",".join(names),
                      "-DfailIfNoTests=false", "-Dsurefire.failIfNoSpecifiedTests=false",
                      "-Dcheckstyle.skip", "-Dspotless.check.skip", "-Dspotless.apply.skip", "-Denforcer.skip", "-Dfmt.skip"]
        if mod != root:
            argv += ["-pl", os.path.relpath(mod, root or "."), "-am"]
        rep = os.path.join(dest, mod, "target", "**", "TEST-*.xml")
        return True, "", Runner("maven", argv, {}, cwd=root, out=rep)
    root = nearest(dest, mod, ["gradlew"])
    if root is None:
        return False, "gradle project without a wrapper", None
    path = os.path.relpath(mod or ".", root or ".")
    task = ("" if path == "." else ":" + path.replace("/", ":") + ":") + "test"
    argv = ["sh", os.path.join(dest, root, "gradlew"), "--no-daemon", "--continue", task]
    for n in names:
        argv += ["--tests", "*" + n]
    env = {"GRADLE_USER_HOME": os.path.join(cache, "gradle"), "ANDROID_HOME": os.environ.get("ANDROID_HOME", "")}
    rep = os.path.join(dest, mod, "build", "test-results", "**", "*.xml")
    return True, "", Runner("gradle", argv, env, cwd=root, out=rep)


def setup_php(dest, tests, cache):
    root = nearest(dest, os.path.dirname(tests[0]), ["composer.json"])
    if root is None:
        return False, "no composer.json above the test file", None
    # in a monorepo the runner is declared further up than the package
    up = root
    while up is not None and not re.search(r'"(phpunit/phpunit|pestphp/pest)"', read(os.path.join(dest, up, "composer.json"))):
        up = nearest(dest, os.path.dirname(up), ["composer.json"]) if up else None
    root = root if up is None else up
    env = {"COMPOSER_CACHE_DIR": cache, "COMPOSER_NO_INTERACTION": "1", "COMPOSER_NO_AUDIT": "1",
           "COMPOSER_NO_SECURITY_BLOCKING": "1",
           "COMPOSER_PROCESS_TIMEOUT": "900"}
    install = ["composer", "install", "--no-progress", "--no-scripts", "--ignore-platform-reqs"]
    rc, out = run(install, cwd=os.path.join(dest, root), timeout=SETUP_T, env=env)
    # a plugin that depends on the project itself: the shallow clone has no tag to take the version from
    name = re.escape(json.loads(read(os.path.join(dest, root, "composer.json")) or "{}").get("name") or "?")
    # packages that need this one as they know it: the version its branch goes by
    extra = json.loads(read(os.path.join(dest, root, "composer.json")) or "{}").get("extra") or {}
    alias = list((extra.get("branch-alias") or {}).values()) or [f"{v}.x-dev" for v in [extra.get("branch-version")] if v]
    if rc != 0 and not alias and '"self.version"' in read(os.path.join(dest, root, "composer.json")):
        seen_dev = re.findall(r"\b(\d+)\.(\d+)\.x-dev", out)  # the branch its own packages are at
        alias = ["%d.%d.x-dev" % max(tuple(map(int, v)) for v in seen_dev)] if seen_dev else []
    if rc != 0 and alias:
        env["COMPOSER_ROOT_VERSION"] = str(alias[-1])
        rc, out = run(install, cwd=os.path.join(dest, root), timeout=SETUP_T, env=env)
    seen = [(0,)]
    while rc != 0 and len(seen) < 5:
        wants = re.findall(rf"requires? {name} [\^~>=v]*(\d+\.\d+\.\d+)", " ".join(out.split()))
        new = max([tuple(map(int, v.split("."))) for v in wants] or [(0,)])
        if new <= seen[-1]:
            break
        seen.append(new)
        env["COMPOSER_ROOT_VERSION"] = ".".join(map(str, new))
        rc, out = run(install, cwd=os.path.join(dest, root), timeout=SETUP_T, env=env)
    if rc != 0:
        return False, out[-900:], None
    run(["composer", "dump-autoload"], cwd=os.path.join(dest, root), timeout=300, env=env)
    bindir = os.path.join(dest, root, "vendor", "bin")
    tool = next((t for t in ("pest", "phpunit", "simple-phpunit") if os.path.exists(os.path.join(bindir, t))), None)
    if not tool:
        return False, "neither pest nor phpunit in vendor/bin", None
    res = os.path.join(dest, ".bench-result")
    # phpunit takes one path; several files become one alternation over their class names
    rel = [os.path.relpath(t, root or ".") for t in tests]
    argv = ["php", "-d", "memory_limit=-1", os.path.join(bindir, tool), "--log-junit", res]
    argv += rel if len(rel) == 1 or tool == "pest" else \
        ["--filter", "/(" + "|".join(os.path.splitext(os.path.basename(r))[0] for r in rel) + ")/"]
    return True, "", Runner(tool, argv, env, cwd=root, out=res)


def setup_elixir(dest, tests, cache):
    root = nearest(dest, os.path.dirname(tests[0]), ["mix.exs"])
    if root is None:
        return False, "no mix.exs above the test file", None
    env = {"MIX_ENV": "test", "HEX_HOME": os.path.join(cache, "hex"), "MIX_HOME": os.path.join(cache, "mix")}
    cwd = os.path.join(dest, root)
    run(["mix", "local.hex", "--force"], cwd=cwd, timeout=300, env=env)
    run(["mix", "local.rebar", "--force"], cwd=cwd, timeout=300, env=env)
    rc, out = run(["mix", "deps.get"], cwd=cwd, timeout=SETUP_T, env=env)
    if rc != 0:
        return False, out[-900:], None
    rel = [os.path.relpath(t, root or ".") for t in tests]
    return True, "", Runner("mix test", ["mix", "test", "--trace", "--no-color"] + rel, env, cwd=root)


def parse_mix(out):
    tests, module = {}, ""
    clean = re.sub(r"\x1b\[[0-9;]*m", "", out).replace("\r", "\n")
    failed = set(re.findall(r"^\s+\d+\) test (.+?) \(", clean, re.M))
    for line in clean.splitlines():
        mo = re.match(r"^(\S+) \[.*\]$", line.strip())
        if mo:
            module = mo.group(1)
        mo = re.match(r"^\s*\* test (.+?) (?:\(([\d.]+)ms\)|\((excluded|skipped)\)) \[L#\d+\]", line)
        if mo:
            tests[f"{module}::{mo.group(1)}"] = "skip" if mo.group(3) else \
                "fail" if mo.group(1) in failed else "pass"
    err = re.search(r"\*\* \(.*", clean)
    return evidence(tests, not tests, err.group(0) if err else "" if tests else clean[-400:])


# The runner follows the test, not the repository: a Go repo can keep Python SDK tests, and a
# Helm chart's YAML tests have no runner here at all.
BY_EXT = {
    ".go": ("Go", setup_go), ".py": ("Python", setup_python), ".rs": ("Rust", setup_rust),
    ".rb": ("Ruby", setup_ruby), ".cs": ("C#", setup_dotnet), ".java": ("Java", setup_jvm),
    ".kt": ("Kotlin", setup_jvm), ".php": ("PHP", setup_php), ".exs": ("Elixir", setup_elixir),
    **{e: ("TypeScript", setup_node) for e in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".mts", ".cjs", ".cts")},
}
CACHE_KEYS = ["Go", "Python", "TypeScript", "Rust", "Ruby", "C#", "Java", "Kotlin", "PHP", "Elixir"]

# A file under a test directory that holds no tests: fixtures, conftest, helpers. Passing one of
# these to a runner either fails or runs nothing.
NOT_A_TEST = re.compile(r"(^|/)(conftest\.py|__init__\.py|(test_|spec_)?helpers?\.\w+|utils?\.\w+|"
                        r"__snapshots__/|fixtures?/|testdata/|mocks?/|__mocks__/|factories/|support/)", re.I)
IS_TEST = {
    ".go": re.compile(r"_test\.go$"),
    ".py": re.compile(r"(^|/)(test_[^/]*|[^/]*_test|tests?)\.py$"),
    ".rb": re.compile(r"_(test|spec)\.rb$|(^|/)test_(?!helper)[^/]+\.rb$"),
    ".exs": re.compile(r"_test\.exs$"),
    ".php": re.compile(r"(Test|Cest|\.test)\.php$|/[a-zA-Z]*[Tt]ests?/[^/]+\.php$"),
}


def pick_tests(dest, test_files):
    """(language, setup, files) for the largest group of test files that one runner can take."""
    groups = {}
    for t in test_files:
        ext = os.path.splitext(t)[1].lower()
        if ext not in BY_EXT or not os.path.exists(os.path.join(dest, t)):
            continue
        rx = IS_TEST.get(ext)
        if (rx and not rx.search(t)) or NOT_A_TEST.search(t):
            # Pest files carry no suffix: they are tests because they call test() or it(). Some PHPUnit
            # projects name theirs *TestCase, and utils.test.ts tests the utils
            if not (ext == ".py" and re.search(r"(^|/)test[^/]*\.py$", t) and not NOT_A_TEST.search(t)
                    and re.search(r"^\s*def test", read(os.path.join(dest, t)), re.M)
                    or ext == ".php" and re.search(r"^(test|it)\(|^\s+public function test", read(os.path.join(dest, t)), re.M)
                    or BY_EXT[ext][0] == "TypeScript" and re.search(r"(^|/)[\w.-]+\.(test|spec)\.[cm]?[jt]sx?$", t)
                    and not re.search(r"(^|/)(__snapshots__|fixtures?|testdata)/", t)):
                continue
        groups.setdefault(BY_EXT[ext][0], []).append(t)
    if not groups:
        return None
    lang, files = max(groups.items(), key=lambda kv: len(kv[1]))
    if lang == "TypeScript":  # browser specs beside unit tests: no unit runner takes them
        unit = [t for t in files if not re.search(r"""from ['"]@playwright/test['"]""", read(os.path.join(dest, t)))]
        files = unit or files
    ext = os.path.splitext(files[0])[1].lower()
    # one package per instance: the files that share the first one's nearest manifest
    return lang, BY_EXT[ext][1], files[:12]


def execute(r, dest):
    """Run a Runner once: (exit code, evidence or None on timeout, tail of the output)."""
    if r.kind == "pytest":
        return run_pytest(r, dest)
    for p in glob.glob(r.out, recursive=True) if r.out else []:
        if os.path.isfile(p):
            os.remove(p)
    for p in junit_beside(r, dest) if r.kind == "minitest" else []:
        os.remove(p)
    limit = 1800 if r.kind in ("cargo test", "maven", "gradle", "dotnet test") else TEST_T
    t0 = time.time()
    rc, out = run(r.argv, cwd=os.path.join(dest, r.cwd), timeout=limit, env=r.env)
    for _ in range(4):
        if r.kind == "vitest" and re.search(r'"testResults": ?\[\]', read(r.out)):
            out += "\nNo test files found"  # with a JSON report only, vitest does not say so
        if r.kind in ("wtr", "playwright"):
            out += " ".join(re.findall(r"[^\n]{0,200}playwright install[^\n]{0,80}", read(r.out))[:1])
        if rc in (0, 124) or not adapt(r, out, dest):
            break
        t0 = time.time()
        rc, out = run(r.argv, cwd=os.path.join(dest, r.cwd), timeout=limit, env=r.env)
    if rc == 124 and time.time() - t0 >= limit - 1:
        return rc, None, out
    files = glob.glob(r.out, recursive=True) if r.out else []
    ev = {
        "go test": lambda: parse_go(out), "vitest": lambda: parse_js_json(r.out),
        "jest": lambda: parse_js_json(r.out), "stencil": lambda: parse_js_json(r.out), "wtr": lambda: parse_js_json(r.out),
        "playwright": lambda: parse_playwright(r.out), "bun": lambda: parse_junit(files),
        "node": lambda: parse_node(files), "mocha": lambda: parse_mocha(out), "ava": lambda: parse_tap(out),
        "cargo test": lambda: parse_cargo(out), "rspec": lambda: parse_rspec(r.out),
        "minitest": lambda: parse_minitest(out), "dotnet test": lambda: parse_trx(files),
        "maven": lambda: parse_junit(files), "gradle": lambda: parse_junit(files),
        "pest": lambda: parse_junit(files), "phpunit": lambda: parse_junit(files),
        "simple-phpunit": lambda: parse_junit(files), "mix test": lambda: parse_mix(out),
    }[r.kind]()
    if r.kind == "minitest" and not ev["tests"] and junit_beside(r, dest):
        ev = parse_junit(junit_beside(r, dest))
    if r.kind == "vitest" and "--globals" not in r.argv and not ev["tests"] and \
            re.search(r"\b(describe|it|test|vi|expect|before\w+|after\w+) is not defined", ev["why"]):
        r.argv.insert(4, "--globals")
        return execute(r, dest)
    if not ev["why"] and rc != 0:
        ev["why"] = " ".join(reason(r.kind, out)[:400].split())
    return rc, ev, out[-900:]


TOOLCHAINS = """<?xml version="1.0"?>
<toolchains>%s</toolchains>
"""


def adapt(r, out, dest=""):
    """Give the build what its own message asks for: Cargo features, another JDK, a browser, the
    config that covers the test. True if changed."""
    if r.kind == "vitest" and "No test files found" in out:
        # the default config leaves these tests out: another one of the project's takes them
        here = os.path.join(dest, r.cwd)
        tried = [a for a in r.argv if a.startswith("--config=")]
        names = sorted(os.path.basename(p) for p in glob.glob(os.path.join(glob.escape(here), "vitest.*.config.*")))
        names.sort(key=lambda n: n.split(".")[1] not in " ".join(x for x in r.argv if x not in tried))
        left = names[names.index(tried[0][9:]) + 1:] if tried and tried[0][9:] in names else names
        if left:
            r.argv = [a for a in r.argv if a not in tried]
            r.argv.insert(4, "--config=" + left[0])
            return True
    if r.kind == "playwright" and re.search(r'Project\(s\) "chromium" not found', out) and "--project=chromium" in r.argv:
        r.argv.remove("--project=chromium")
        return True
    if r.kind == "jest" and re.search(r"No tests found|failed to parse a file|did not match", out) and "npx" in r.argv[:1]:
        # `jest` alone reads one config; projects with several name them in their scripts
        names = sorted({os.path.basename(p) for g in ("jest.*.config.*", "*.jest.config.*", "jest.config.*.*")
                        for p in glob.glob(os.path.join(glob.escape(os.path.join(dest, r.cwd)), g))} - {"jest.config.d.ts"})
        tried = [a[9:] for a in r.argv if a.startswith("--config=")]
        left = names[names.index(tried[0]) + 1:] if tried and tried[0] in names else [] if tried else names
        if left:
            r.argv = [a for a in r.argv if not a.startswith("--config=")]
            r.argv.insert(3, "--config=" + left[0])
            return True
    if "playwright install" in out and r.kind in ("vitest", "jest", "wtr", "playwright") and "BENCH_BROWSER" not in r.env:
        r.env["BENCH_BROWSER"] = "1"
        run(["npx", "-y", "playwright", "install", "--with-deps", "chromium"], cwd=os.path.join(dest, r.cwd),
            timeout=600, env=r.env)
        return True
    if r.peers and re.search(r"Cannot find (?:package|module) '(?:@[\w.-]+/)?[\w.-]+'", out):
        # npm was told to leave peer dependencies out, which most trees install without; this one needs them
        where, install = r.peers
        r.peers = []
        for base, dirs, _ in os.walk(os.path.join(dest, where)):  # npm cannot repair the tree it left out
            if "node_modules" in dirs:
                shutil.rmtree(os.path.join(base, "node_modules"), ignore_errors=True)
            dirs[:] = [x for x in dirs if x not in ("node_modules", ".git")]
        return run(install, cwd=os.path.join(dest, where), timeout=SETUP_T, env=r.env)[0] == 0
    if r.kind == "dotnet test" and re.search(r"GitVersioning", out) and "BENCH_DEEP" not in r.env:
        # its build number is counted over the history, which a shallow clone does not have
        r.env["BENCH_DEEP"] = "1"
        return run(["git", "fetch", "-q", "--unshallow", "origin"], cwd=dest, timeout=CLONE_T)[0] == 0
    wanted = sorted({f for g in re.findall(r"requires the features: (.+)", out) for f in re.findall(r"`([\w./-]+)`", g)})
    if r.kind == "cargo test" and wanted and "--features" not in r.argv:
        r.argv[2:2] = ["--features", ",".join(wanted)]
        return True
    newest = os.environ.get("JAVA_HOME_25_X64")
    if r.kind in ("maven", "gradle") and newest and "JAVA_HOME" not in r.env and \
            re.search(r"invalid (target|source) release|release version \d+ not supported|"
                      r"languageVersion=2\d|requires at least JVM runtime version 2\d", out):
        r.env["JAVA_HOME"] = newest
        return True
    # a build tool older than the JDK it runs on
    older = os.environ.get("JAVA_HOME_17_X64") if "JAVA_HOME" not in r.env else os.environ.get("JAVA_HOME_11_X64")
    if r.kind in ("maven", "gradle") and older and older != r.env.get("JAVA_HOME") and \
            re.search(r"Unsupported class file major version (6\d|55)", out):
        r.env["JAVA_HOME"] = older
        return True
    renamed = r.kind == "gradle" and "not found in root project" in out and "-p" not in r.argv and \
        next((a for a in r.argv if a.startswith(":") and a.endswith(":test")), None)
    if renamed:  # the project goes by another name than its directory, where `test` still means it
        i = r.argv.index(renamed)
        r.argv[i:i + 1] = ["-p", renamed[1:-5].replace(":", "/"), "test"]
        return True
    newer = re.search(r"requires go >= (\d+\.\d+(?:\.\d+)?) \(running go", out)
    if r.kind == "go test" and newer and "GOTOOLCHAIN" not in r.env:
        r.env["GOTOOLCHAIN"] = "go" + newer.group(1) + (".0" if newer.group(1).count(".") == 1 else "")
        return True
    if r.kind == "minitest" and "cannot load such file" in out and "-I." not in r.argv:
        r.argv[3:3] = ["-I."]
        return True
    if r.kind == "vitest" and "Cannot find package 'vite'" in out and "BENCH_VITE" not in r.env and not r.peers:
        # a project that keeps peer dependencies out for good: the one vitest starts with, at its own range
        r.env["BENCH_VITE"] = "1"
        home = nearest(dest, r.cwd, ["node_modules/vitest/package.json"])
        own = package_json(os.path.join(dest, home or "", "node_modules", "vitest"))
        want = (own.get("peerDependencies") or {}).get("vite") or (own.get("dependencies") or {}).get("vite")
        return bool(want) and run(["npm", "install", "--no-save", "--ignore-scripts", "--legacy-peer-deps", "--no-audit",
                                   "--no-fund", f"vite@{want}"], cwd=os.path.join(dest, home or ""), timeout=SETUP_T, env=r.env)[0] == 0
    if r.kind == "gradle" and "Unknown command-line option '--tests'" in out:  # Android names its test task by variant
        i = next((i for i, a in enumerate(r.argv) if a.endswith(":test") or a == "test"), None)
        if i is not None:
            r.argv[i] = r.argv[i][:-4] + "testDebugUnitTest"
            return True
    if r.kind == "maven" and "Cannot find matching toolchain" in out and "-t" not in r.argv:
        jdks = [(v, os.environ.get(f"JAVA_HOME_{v}_X64")) for v in (8, 11, 17, 21, 25)]
        path = os.path.join(dest, ".bench-toolchains.xml")
        with open(path, "w") as f:
            f.write(TOOLCHAINS % "".join(
                f"<toolchain><type>jdk</type><provides><version>{n}</version></provides>"
                f"<configuration><jdkHome>{home}</jdkHome></configuration></toolchain>"
                for v, home in jdks if home for n in ([v, "1.8"] if v == 8 else [v])))
        r.argv += ["-t", path]
        return True
    # a sibling module that is only complete once packaged (shaded classes)
    if r.kind == "maven" and "-am" in r.argv and "test" in r.argv and re.search(r"package \S+ does not exist|module not found: ", out):
        r.argv[r.argv.index("test")] = "package"
        return True
    return False


def reason(kind, out):
    """The lines of a failed run that say what happened, which most tools bury."""
    if kind == "maven":
        said = [x[8:] for x in out.splitlines() if x.startswith("[ERROR] ") and len(x) > 12]
        return " | ".join(said[:5]) or out[-400:]
    if kind == "gradle":
        mo = re.search(r"(?:^.*error: .*\n)|\* What went wrong:\n(?:.*\n){1,5}", out, re.M)
        return mo.group(0) if mo else out[-400:]
    if kind == "pytest":  # the end of a traceback, not where it starts
        said = re.findall(r"^E   +(\S.*)", out, re.M)
        if said:
            return (first_error(out).splitlines() or [""])[0][:150] + " | " + said[-1][:240]
    return first_error(out) or out[-400:]


def first_error(out):
    """The first line that names an error, with the two after it."""
    mo = re.search(r"^.*\berror (?:CS|MSB|NU|NETSDK)\d+.*", out, re.M)
    if mo:
        return mo.group(0)[-400:]
    mo = re.search(r"^(?:E  .*|ERROR\b.*|INTERNALERROR> \w*Error.*|.*\b\w*(?:Error|Exception)\b\)?:? .*|"
                   r".*\((?:\w+::)*\w*Error\).*|.*Cannot find (?:module|package).*)(?:\n.*){0,2}", out, re.M)
    return mo.group(0)[:400] if mo else ""


def command(r):
    return (f"cd {shlex.quote(r.cwd)} && " if r.cwd else "") + shlex.join(r.argv)
