Each model gets the repository at the base commit with the pull request's tests already in place, and
the names of the ones that fail. It can read, search and edit files of that checkout. It has no shell,
no network, no git history, no user configuration, and cannot run the tests. One attempt per bug, with
the default settings of `claude -p`. The prompt is in `scripts/predict.py`, every patch in
`eval/predictions/`. A bug is resolved when all its failing tests pass and no test that passed before
fails; edits to test files are discarded. Costs are at list price.

The sample (`eval/sample.json`) was drawn at random on 22 December 2026 from the 254 provider-facing
instances on record that day that were merged since 1 December 2026, whose test ran and failed at base
and with every test passing after the fix, at most three per repository.
