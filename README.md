# llm-integration-bench

A benchmark of real bug fixes in the code between applications and language models: streaming, tool
calls, token and cost accounting, provider API changes, retired model names. Every instance is a pull
request that the maintainers of an open source project merged, with a test that fails without the fix
and passes with it.

<!-- figures -->
_Updated 2026-12-30._

|  |  |
| --- | --- |
| Runnable instances | **3,817** of 4,554 merged fixes attempted (84%) |
| Provider-facing | 1,382 |
| Repositories | 576 |
| Languages | Python 1,307, Go 1,065, TypeScript 821, Ruby 164, C# 157, Java 116, PHP 100, Rust 56, Kotlin 17, Elixir 14 |

Models on 98 provider-facing bugs merged since 1 December 2026, reading and editing only, one attempt:

| Model | Resolved | Rate | 95% interval | Mean cost per bug |
| --- | --- | --- | --- | --- |
| `claude-sonnet-5-6` | 97 of 98 | 99% | 94% to 100% | $0.12 |
| `claude-opus-5-6` | 95 of 98 | 97% | 91% to 99% | $0.27 |
| `claude-haiku-5-5` | 91 of 98 | 93% | 86% to 96% | $0.01 |

<!-- /figures -->

The full tables are in [RESULTS.md](RESULTS.md), and the kinds of bug and how often each recurs in
[taxonomy.md](taxonomy.md).

## What an instance is

At the pull request's base commit:

```
base + its tests                 ->  some test FAILS
base + its tests + its code      ->  that test PASSES, and nothing that passed before fails
```

Both results have to hold on a second run. Results are read test by test from the runner's own
report, never from an exit code, which looks the same for a failed assertion and a missing dependency.

## Use it

`data/instances.jsonl` has one instance per line: repository, base commit, test files, the tests that
must go from failing to passing (`fail_to_pass`), category and size. [data/README.md](data/README.md)
describes the fields. The diffs are in [merge-log-data](https://github.com/pcbeingused33/merge-log-data),
at `fixes/<owner>/<repo>/<number>.json`.

To score a model, write its patches as `{"repo", "number", "model", "patch", "error": null}` lines and run:

```sh
git clone --depth 1 https://github.com/pcbeingused33/merge-log-data ../merge-log-data
python3 -I scripts/grade.py ../merge-log-data eval/sample.json /tmp/bench grades.jsonl my_patches.jsonl
```

The grader runs the merged fix first, in the same environment, and leaves a bug out when that does not
work. Only the Python standard library is needed, plus the toolchain of each language you grade
(`scripts/check_env.sh`). It installs and runs third-party code: use a throwaway machine or container.

## How it is built

| Step | Script |
| --- | --- |
| Score every merged fix from its diff: has a test, can run offline, no lockfiles | `scripts/score_fixes.py` |
| Find the base commit by matching the recorded diff against the real files | `scripts/reproduce.py` |
| Install, run and read the tests, in ten languages | `scripts/runners.py` |
| Rebuild every published figure | `scripts/report.py` |

A [workflow](.github/workflows/reproduce.yml) does this once a day for the fixes merged since the last
run. The jobs that run third-party code have no secrets and cannot write to this repository.

## Limits

- **One author.** Every fix comes from pull requests opened by one account, most of them written with
  AI assistance, in good part by Claude models, and disclosed as such. They are the bugs that process
  finds and can fix, so rates here are probably higher than on bugs chosen another way, and Claude
  models may have an edge.
- **The tests come with the fix.** The same pull request wrote both. A test shows that two states differ;
  it does not prove that the behaviour is the best one, although a maintainer accepted it.
- **Mostly small.** Many fixes change fewer than 20 lines.
- **Public.** A model trained after a fix was merged may have seen it.
- **The model evaluation is close to its ceiling.** With the failing tests in view, nearly every sampled
  bug is repaired, so it does not rank the models. [RESULTS.md](RESULTS.md#models) says how to read it.
- **Environments age.** Dependencies are installed when an instance runs, so a package withdrawn from its
  registry can stop one that used to work. It has happened to `opengeos/geoai`, whose installation needs
  `overturemaps`.
- **Not all of it is about language models.** Projects that use a model also have ordinary bugs. Those are
  kept and marked `"provider_facing": false`; the split is made by a classifier that agrees with hand
  labels in 55 of 60 cases.

## Licence

The scripts are MIT. Titles and diffs belong to their authors and keep the licence of their project.
Version 0.1, from November 2026, is in [archive/v0.1](archive/v0.1).
