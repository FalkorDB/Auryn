# Test impact on real projects

How many tests Auryn's test-impact analysis saves on seven open source projects, and whether it ever leaves
out a test that would have failed. [`release.yml`](../../.github/workflows/release.yml) runs it: a release
that doesn't pass is not published.

| Project | Language | Tests saved by 1.15.11 |
|---|---|---|
| networkx | Python | 90% |
| httpx | Python | 68% |
| zap | Go | 68% |
| jsoup | Java | 58% |
| werkzeug | Python | 57% |
| black | Python | 48% |
| scrapy | Python | 48% |

Every release's numbers are in [`history.json`](history.json).

## What is measured

- **Savings:** the share of the tests that are not selected, averaged over recent merged changes of the project.
  Coverage is recorded once, before the oldest change; each change is then applied on its own, as a pull
  request would be. The selected tests are not run: the size of the selection is what counts, not time.
- **Changes counted:** commits that touch code. One that also touches a build, dependency or CI file is left
  out, as it runs every test on purpose. So is one that only touches documentation, as it runs none.
- **Safety:** a sample of the functions in the files those changes touch (up to eight per project) are made to
  fail, one at a time. Every test that fails then must have been selected. It is a sample: passing doesn't prove
  that no test can ever be missed.

## What stops a release

On any project:

- a failing test that was not selected;
- fewer tests saved than by the last release (by more than one percentage point);
- under 50% of the tests saved. black and scrapy are known to be under, with the reason in
  [`projects.json`](projects.json) (`under_floor`); they still may not get worse;
- no result.

## Run it

[`tia-savings.yml`](../../.github/workflows/tia-savings.yml) runs every project, on a pull request that changes
this folder or when started by hand. For one project
(it works in `tia-work/`, which it deletes first; `--work` names another folder):

```bash
rm -rf results && mkdir -p results/httpx   # an older result would be judged as this run's
uv run python benchmarks/tia_projects/replay.py httpx --auryn "$PWD/.venv/bin/auryn" --out results/httpx/result.json &&
uv run python benchmarks/tia_projects/gate.py results   # a project with no result counts as failed
```

After a release, its numbers go into `history.json` (the line the run's `gate` job prints), and the next
release is held to them.
