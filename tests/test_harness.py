"""How the harness reads runners and decides validity. Run with: python -m unittest discover tests"""
import json
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import reproduce  # noqa: E402
import runners  # noqa: E402


def ev(errored=False, **tests):
    return dict(tests=tests, errored=errored, why="", tail="")


class Compare(unittest.TestCase):
    def test_only_the_test_that_changes_state_counts(self):
        f2p, p2f = reproduce.compare(ev(a="fail", b="pass", c="fail"), ev(a="pass", b="pass", c="fail"))
        self.assertEqual((f2p, p2f), (["a"], []))

    def test_a_test_missing_at_base_counts_only_when_something_could_not_load(self):
        self.assertEqual(reproduce.compare(ev(b="pass"), ev(a="pass", b="pass"))[0], [])
        self.assertEqual(reproduce.compare(ev(errored=True), ev(a="pass"))[0], ["a"])

    def test_a_test_the_fix_breaks_rules_the_instance_out(self):
        with self.assertRaises(reproduce.Stop) as cm:
            reproduce.verdict({}, ev(a="fail", b="pass"), ev(a="pass", b="fail"))
        self.assertEqual(cm.exception.args[0], "STILL_FAILS_AFTER_FIX")

    def test_tests_that_skip_themselves_are_not_a_pass(self):
        with self.assertRaises(reproduce.Stop) as cm:
            reproduce.verdict({}, ev(a="skip"), ev(a="skip"))
        self.assertEqual(cm.exception.args[0], "SKIPPED")


class Parsers(unittest.TestCase):
    def junit(self, xml):
        with tempfile.NamedTemporaryFile("w", suffix=".xml") as f:
            f.write(xml)
            f.flush()
            return runners.parse_junit([f.name])

    def test_pytest_import_error_is_not_a_test_result(self):
        got = self.junit('<testsuites><testsuite tests="1" errors="1"><testcase classname="" name="tests.test_x">'
                         '<error message="collection failure">ImportError: no x</error></testcase></testsuite></testsuites>')
        self.assertTrue(got["errored"])

    def test_junit_states(self):
        got = self.junit('<testsuite><testcase classname="t" name="a"/><testcase classname="t" name="b"><failure message="m"/>'
                         '</testcase><testcase classname="t" name="c"><skipped/></testcase></testsuite>')
        self.assertEqual(got["tests"], {"t::a": "pass", "t::b": "fail", "t::c": "skip"})
        self.assertFalse(got["errored"])

    def test_a_missing_result_file_is_an_error_not_zero_failures(self):
        self.assertTrue(runners.parse_junit(["/nonexistent"])["errored"])

    def test_go(self):
        line = lambda **k: json.dumps(k)
        out = "\n".join([line(Action="pass", Package="p", Test="A"), line(Action="fail", Package="p", Test="B"),
                         line(Action="fail", Package="p")])
        got = runners.parse_go(out)
        self.assertEqual(got["tests"], {"p::A": "pass", "p::B": "fail"})
        self.assertFalse(got["errored"])
        self.assertTrue(runners.parse_go(line(Action="fail", Package="q"))["errored"])

    def test_cargo(self):
        got = runners.parse_cargo("     Running tests/a.rs (target/x)\ntest one ... ok\ntest two ... FAILED\n"
                                  "test three ... ignored, needs net\n\nerror: test failed, to rerun pass `--test a`\n")
        self.assertEqual(list(got["tests"].values()), ["pass", "fail", "skip"])
        self.assertFalse(got["errored"])
        self.assertTrue(runners.parse_cargo("error[E0425]: cannot find function `x`\n")["errored"])

    def test_minitest_and_mix(self):
        got = runners.parse_minitest("FooTest#test_a = 0.01 s = .\nFooTest#test_b = 0.00 s = F\n")
        self.assertEqual(got["tests"], {"FooTest#test_a": "pass", "FooTest#test_b": "fail"})
        got = runners.parse_mix("FooTest [test/foo_test.exs]\n  * test a (1.0ms) [L#3]\n  * test b (0.1ms) [L#9]\n\n"
                                "  1) test b (FooTest)\n")
        self.assertEqual(got["tests"], {"FooTest::a": "pass", "FooTest::b": "fail"})


    def test_tap(self):
        got = runners.parse_tap("TAP version 13\nok 1 - a\nnot ok 2 - b\n  ---\n  message: bad\nok 3 - c # SKIP\n1..3\n")
        self.assertEqual(got["tests"], {"tap::a": "pass", "tap::b": "fail", "tap::c # SKIP": "skip"})
        self.assertIn("message: bad", got["why"])
        self.assertTrue(runners.parse_tap("Error: cannot find module")["errored"])

    def test_reason_finds_the_buried_line(self):
        out = "[INFO] x\n[ERROR] COMPILATION ERROR :\n[ERROR] A.java:[3,1] cannot find symbol\n[ERROR] \n[INFO] end\n"
        self.assertEqual(runners.reason("maven", out), "COMPILATION ERROR : | A.java:[3,1] cannot find symbol")
        out = "x\n* What went wrong:\nExecution failed for task ':test'.\n> No tests found\n\n* Try:\n> Run\n"
        self.assertIn("No tests found", runners.reason("gradle", out))


    def test_first_error(self):
        out = "x\n/a/b.rb:3:in 'Kernel.require': cannot load such file -- foo (LoadError)\n\tfrom y\n\tfrom z\n\tfrom w\n"
        self.assertIn("cannot load such file -- foo", runners.reason("minitest", out))
        self.assertIn("No module named 'x'", runners.reason("pytest", "tests/a.py:1\nE   ModuleNotFoundError: No module named 'x'\n"))

    def test_adapt_adds_what_the_build_asks_for(self):
        r = runners.Runner("cargo test", ["cargo", "test", "--test", "a"])
        out = "error: target `a` in package `p` requires the features: `x`, `y-z`\nConsider enabling them\n"
        self.assertTrue(runners.adapt(r, out))
        self.assertEqual(r.argv[:4], ["cargo", "test", "--features", "x,y-z"])
        self.assertFalse(runners.adapt(r, out))


    def test_adapt_tries_the_other_vitest_configs_in_turn(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("vitest.config.ts", "vitest.e2e.config.ts", "vitest.browser.config.ts"):
                (Path(d) / name).write_text("")
            r = runners.Runner("vitest", ["npx", "-y", "vitest", "run", "--reporter=json", "src/e2e/a.test.ts"])
            out = "No test files found, exiting with code 1\n"
            self.assertTrue(runners.adapt(r, out, d))
            self.assertEqual(r.argv[4], "--config=vitest.e2e.config.ts")
            self.assertTrue(runners.adapt(r, out, d))
            self.assertEqual(r.argv[4], "--config=vitest.browser.config.ts")
            self.assertFalse(runners.adapt(r, out, d))
            self.assertEqual(sum(x.startswith("--config") for x in r.argv), 1)

    def test_adapt_picks_an_older_jdk_once_per_version(self):
        r = runners.Runner("gradle", ["sh", "gradlew", "test"])
        with unittest.mock.patch.dict("os.environ", {"JAVA_HOME_17_X64": "/17", "JAVA_HOME_11_X64": "/11"}):
            out = "BUG! Unsupported class file major version 65"
            self.assertTrue(runners.adapt(r, out))
            self.assertEqual(r.env["JAVA_HOME"], "/17")
            self.assertTrue(runners.adapt(r, out.replace("65", "61")))
            self.assertEqual(r.env["JAVA_HOME"], "/11")
            self.assertFalse(runners.adapt(r, out))

    def test_mocha_options_come_from_the_projects_script(self):
        flags, env = runners.mocha_options({"build": "tsc", "test": "A_CA=./ca.pem TS_FILES=true mocha -r ts-node/register 'test/**/*.ts'"})
        self.assertEqual(flags, ["-r", "ts-node/register"])
        self.assertEqual(env, {"A_CA": "./ca.pem", "TS_FILES": "true"})
        self.assertEqual(runners.mocha_options({"test": "karma start"}), ([], {}))

    def test_pytest_reason_is_the_end_of_the_traceback(self):
        out = "ImportError while loading conftest 'c.py'.\nc.py:1: in <module>\nE   ImportError: libfoo.so is missing\n"
        self.assertIn("libfoo.so is missing", runners.reason("pytest", out))

    def test_what_counts_as_a_test_file(self):
        with tempfile.TemporaryDirectory() as d:
            files = {"src/utils.test.ts": "", "src/utils.ts": "", "test/helpers.js": "", "test/test_mata.rb": "", "test/test_helper.rb": "",
                     "tests/Unit/ATestCase.php": "<?php\n    public function testA() {}\n", "tests/TestCase.php": "<?php abstract class TestCase {}\n",
                     "e2e/a.spec.ts": "import { test } from '@playwright/test'\n"}
            for name, text in files.items():
                (Path(d) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(d) / name).write_text(text)
            pick = lambda *names: (runners.pick_tests(d, names) or [None] * 3)[2]
            self.assertEqual(pick("src/utils.ts", "test/helpers.js", "e2e/a.spec.ts", "src/utils.test.ts"), ["src/utils.test.ts"])
            self.assertEqual(pick("e2e/a.spec.ts"), ["e2e/a.spec.ts"])
            self.assertEqual(pick("test/test_helper.rb", "test/test_mata.rb"), ["test/test_mata.rb"])
            self.assertEqual(pick("tests/TestCase.php", "tests/Unit/ATestCase.php"), ["tests/Unit/ATestCase.php"])

    def test_the_database_server_a_rails_app_wants(self):
        lock = "GEM\n  specs:\n    mysql2 (0.5.6)\n"
        self.assertEqual(runners.rails_adapter("# postgres works too\nadapter: mysql2\nencoding: utf8mb4", lock), "mysql2")
        self.assertEqual(runners.rails_adapter("adapter: postgresql", "GEM\n  specs:\n    pg (1.5)\n"), "postgresql")
        self.assertEqual(runners.rails_adapter("adapter: <%= ENV['X'] || 'trilogy' %>", ""), "trilogy")
        self.assertEqual(runners.rails_adapter("adapter: sqlite3", ""), "")

    def test_npm_peers_are_added_when_one_is_missing(self):
        r = runners.Runner("vitest", ["npx", "-y", "vitest", "run"], peers=["", ["true"]])
        out = "Error [ERR_MODULE_NOT_FOUND]: Cannot find package 'vite' imported from /x/cli.js"
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(runners.adapt(r, out, d))
            self.assertFalse(runners.adapt(r, out, d))

    def test_playwright_results_and_its_browser(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "r.json"
            spec = lambda title, ok, status: {"title": title, "ok": ok, "tests": [{"results": [{"status": status, "error": {"message": "no"}}]}]}
            f.write_text(json.dumps({"suites": [{"title": "a.spec.ts", "specs": [spec("one", True, "passed")],
                                                 "suites": [{"title": "s", "specs": [spec("two", False, "failed"), spec("three", True, "skipped")]}]}]}))
            got = runners.parse_playwright(str(f))
            self.assertEqual(got["tests"], {"a.spec.ts::one": "pass", "a.spec.ts::s::two": "fail", "a.spec.ts::s::three": "skip"})
            f.write_text('{"suites": [], "errors": [{"message": "boom"}]}')
            self.assertTrue(runners.parse_playwright(str(f))["errored"])

    def test_adapt_uses_the_android_test_task(self):
        r = runners.Runner("gradle", ["sh", "gradlew", ":lib:test", "--tests", "*A"])
        out = "Problem configuring task :lib:test from command line.\n> Unknown command-line option '--tests'."
        self.assertTrue(runners.adapt(r, out))
        self.assertEqual(r.argv[2], ":lib:testDebugUnitTest")
        self.assertFalse(runners.adapt(r, out))

    def test_unittest_files_without_an_underscore(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "test").mkdir()
            (Path(d) / "test/testann.py").write_text("class T:\n    def testOne(self): pass\n")
            (Path(d) / "test/testdata.py").write_text("X = 1\n")
            self.assertEqual(runners.pick_tests(d, ["test/testann.py", "test/testdata.py"])[2], ["test/testann.py"])

    def test_adapt_runs_a_renamed_gradle_project_from_its_directory(self):
        r = runners.Runner("gradle", ["sh", "gradlew", "--continue", ":a:b:test", "--tests", "*A"])
        out = "Cannot locate tasks that match ':a:b:test' as project 'a' not found in root project 'x'."
        self.assertTrue(runners.adapt(r, out))
        self.assertEqual(r.argv[2:6], ["--continue", "-p", "a/b", "test"])
        self.assertFalse(runners.adapt(r, out))

    def test_adapt_takes_the_go_a_module_requires(self):
        r = runners.Runner("go test", ["go", "test"])
        out = "go: example.com/x@v1 requires go >= 1.27.4 (running go 1.27.3)"
        self.assertTrue(runners.adapt(r, out))
        self.assertEqual(r.env["GOTOOLCHAIN"], "go1.27.4")
        self.assertFalse(runners.adapt(r, out))

    def test_the_library_sqlalchemy_asks_for_can_be_installed(self):
        mo = runners.SAID_MISSING.search("ValueError: ensure the Python 'greenlet' library is installed. In order to")
        self.assertEqual(mo.group(3), "greenlet")
        self.assertIn(mo.group(3), runners.HEALABLE)

    def test_a_file_that_does_not_load_is_not_a_failed_test(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "r.xml"
            f.write_text('<testsuites><testcase name="test/local.mjs" classname="test"><failure message="test failed"/>'
                         '</testcase><testcase name="adds" classname="test"/></testsuites>')
            got = runners.parse_node([str(f)])
        self.assertEqual(got["tests"], {"test::adds": "pass"})
        self.assertTrue(got["errored"])

    def test_python_for_stays_inside_the_project_bounds(self):
        with tempfile.TemporaryDirectory() as d:
            for spec, want in ((">=3.9", "3.12"), (">=3.14", "3.14"), (">=3.9,<3.12", "3.11"), ("^3.10", "3.12"), ("==3.11.*", "3.11")):
                (Path(d) / "pyproject.toml").write_text(f'[project]\nrequires-python = "{spec}"\n')
                self.assertEqual(runners.python_for(d), want, spec)


    def test_pnpm_major_from_the_range_a_project_accepts(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(
                runners, "node_tool", lambda cache, name, version: version):
            for pin, want in (("^9.0.0 || ^10.0.0", "10"), (">= 8.6.0", "pnpm"), ("10.x", "10"), ("9.1.2", "9.1.2"), ("", "pnpm")):
                (Path(d) / "package.json").write_text(json.dumps({"engines": {"pnpm": pin}}))
                self.assertEqual(runners.pnpm_bin(d, d), [want], pin)

    def test_rails_lock_survives_losing_its_bundler_line(self):
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(runners, "run", lambda *a, **k: (0, "")):
            (Path(d) / "Gemfile").write_text('source "https://rubygems.org"\nruby "3.3.1"\ngem "pagy"\n')
            (Path(d) / "Gemfile.lock").write_text("GEM\n  specs:\n    pagy (9.3.5)\n\nBUNDLED WITH\n   2.6.7\n")
            (Path(d) / "test").mkdir()
            runners.setup_ruby(d, ["test/a_test.rb"], d)
            self.assertIn("pagy (9.3.5)", (Path(d) / "Gemfile.lock").read_text())
            self.assertNotIn("BUNDLED", (Path(d) / "Gemfile.lock").read_text())
            self.assertNotIn("3.3.1", (Path(d) / "Gemfile").read_text())


class PoetryLock(unittest.TestCase):
    def test_locked_versions_become_constraints(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "pyproject.toml").write_text('[tool.poetry]\nname = "x"\n[tool.poetry.extras]\nweb = ["flask"]\n')
            self.assertEqual(runners.poetry_lock(str(d), str(d)), (None, []))
            (d / "poetry.lock").write_text('[[package]]\nname = "flask"\nversion = "3.0.0"\ndescription = ""\n\n'
                                           '[[package]]\nname = "np"\nversion = "1"\n\n[[package]]\nname = "np"\nversion = "2"\n')
            path, extras = runners.poetry_lock(str(d), str(d))
            self.assertEqual(extras, ["web"])
            self.assertEqual(Path(path).read_text(), "flask==3.0.0\n")  # two versions of np: left free


class MergeResults(unittest.TestCase):
    def test_a_shard_cannot_add_instances_fields_or_paths(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            row = dict(repo="o/r", number=1, lang="Go", title="t", url="u", verdict="maybe")
            (d / "scored.json").write_text(json.dumps([row]))
            good = dict(repo="o/r", number=1, outcome="SETUP_FAIL", title="changed", extra="x",
                        detail="/mnt/bench/w12/o__r-1/a.go: no such file")
            lines = [good, dict(good, repo="evil/r"), dict(good, outcome="WHATEVER"), ["not a record"]]
            (d / "s.jsonl").write_text("\n".join(map(json.dumps, lines)) + "\nnot json\n")
            subprocess.run([sys.executable, str(ROOT / "scripts/merge_results.py"), str(d / "scored.json"),
                            str(d / "pool.jsonl"), str(d / "s.jsonl")], check=True, capture_output=True)
            got = [json.loads(x) for x in (d / "pool.jsonl").read_text().splitlines()]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["title"], "t")
        self.assertNotIn("extra", got[0])
        self.assertEqual(got[0]["detail"], "<instance>/a.go: no such file")

    def test_strings_shaped_like_credentials_are_withheld(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        import merge_results
        row = dict(repo="o/r", number=1, lang="Go", title="fix(cohere): x", url="u")
        name, sha = "Test" + "Ab" * 18, "ab" * 20
        rec = dict(outcome="REPRODUCED", base=sha, fail_to_pass=["pkg::" + name, "pkg::TestShort"], detail="key sk-" + "a" * 30)
        got = merge_results.clean(rec, row)
        self.assertEqual(got["base"], sha)
        self.assertEqual(got["fail_to_pass"], ["pkg::" + merge_results.WITHHELD, "pkg::TestShort"])
        self.assertNotIn("sk-", got["detail"])
        self.assertIn(name, merge_results.clean(rec, dict(row, title="other"))["fail_to_pass"][0])


if __name__ == "__main__":
    unittest.main()
