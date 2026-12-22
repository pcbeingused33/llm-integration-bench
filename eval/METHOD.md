Each model gets the repository at the base commit with the pull request's tests already in place, and
the names of the ones that fail. It can read, search and edit files of that checkout. It has no shell,
no network, no git history, no user configuration, and cannot run the tests. One attempt per bug, with
the default settings of `claude -p`. The prompt is in `scripts/predict.py`, every patch in
`eval/predictions/`. A bug is resolved when all its failing tests pass and no test that passed before
fails; edits to test files are discarded. Costs are at list price.

The sample (`eval/sample.json`) was drawn at random on 22 December 2026 from the 254 provider-facing
instances on record that day that were merged since 1 December 2026, whose test ran and failed at base
and with every test passing after the fix, at most three per repository.

How to read it:

- **It is close to its ceiling.** With the failing tests in view, these models repair nearly every bug
  of the sample, so it says that the task is within reach of all three and little about which is better.
  In a paired exact test only Haiku against Sonnet falls under p = 0.05, and not after correcting for
  three comparisons.
- **It measures a model with its tools.** The `Edit` tool of Claude Code 2.1.355 removes a trailing space
  from the text it inserts, except in Markdown files. That is behind two of the three bugs that
  Opus misses (`class OllamaClient extends` became `class OllamaClientextends`): without a way to run
  anything, the model did not notice. Those patches are kept and graded as they are.
- **The fixes were not copied.** Taking the added lines of a patch and of the merged fix together, the
  median share present in both is between 14% and 24%, depending on the model. The whole sample was
  merged in December 2026, after the training data of the three models ends ([October 2026 for Opus and
  Sonnet, June for Haiku](https://platform.claude.com/docs/en/models/overview)).
- **The grader does not give passes away.** A control patch that fixes nothing, graded in the same way,
  resolves none of the 99 bugs that could be graded (`eval/control-grades.jsonl`).
