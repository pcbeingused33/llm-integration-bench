# Data

`instances.jsonl` is the benchmark, one JSON object per line. `corpus.json` records the
`merge-log-data` commit, the counts and the tool versions it was built with. Both are rebuilt by
`scripts/report.py`. `labels/` holds the hand labels behind the classifier's accuracy: 30 used to tune
its rules (`dev.json`) and 60 held out and scored once (`test.json`).

| Field | Meaning |
| --- | --- |
| `instance_id` | `owner__repo-number` |
| `repo`, `pull_request`, `url`, `title`, `merged_at` | The upstream pull request |
| `category`, `provider_facing` | Read from the diff by `scripts/classify.py` |
| `repo_language`, `runner_language`, `runner` | Main language of the repository, language of the test, and what runs it |
| `repo_stars`, `code_lines_changed` | Size of the project and of the change, without tests |
| `base_commit`, `base_found_in` | The commit to start from, and where it was found. Fetch it directly: `git fetch --depth 1 origin <base_commit>` |
| `test_files` | The test files that are run |
| `fail_to_pass`, `fail_to_pass_count` | The tests that fail at base and pass with the fix (the list stops at 50) |
| `fail_kind` | `assertion`: the test ran and failed at base. `could_not_load`: it did not load or compile there, because it uses something the fix adds |
| `tests_at_base`, `tests_with_fix` | How many tests ran, failed and were skipped |
| `all_pass_with_fix` | Whether every test that ran passes with the fix. When false, others fail before and after |

A string shaped like a credential is replaced by `<withheld: looks like a credential>`, even when it is
only a long test name.

`results/pool.jsonl` has the outcome of every fix attempted, including the ones that are not instances and why.
