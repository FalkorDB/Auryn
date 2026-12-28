# ADR 0010 — Opt-in test-impact telemetry

Status: **Proposed.** Date: 2026-12-27.

Builds on the test-impact action (`FalkorDB/auryn-test-impact`) and its coverage graph.

## Context

The test-impact action (TIA) picks the tests a pull request needs. Today we learn how much time it
saves, and whether it ever skipped a test that mattered, only by scraping public CI logs of our own
repositories and upstream forks. Users can't see their own savings, and we can't show a credible
global number. The savings UI is designed (repository pages, per-org totals, a global public page);
this ADR decides what the action sends to feed it, and the promise we make about it.

## Decision

**1. Off by default, two levels.** A new action input, `telemetry: off | counts | dashboard`
(default `off`).

- `counts`: anonymous numbers. They appear on no named page, only as one "unlisted" line of the
  global page ("plus 41 unlisted repositories: 1,920 hours saved"), never mixed into a listed total.
- `dashboard`: the same numbers with the PR number and author type, stored under the repository and
  its org. Every repository, public or private, gets the same **repository page**. The page of a
  private repository, and of a public one that didn't ask to be listed, is visible only to members
  of its GitHub org, or, for a repository owned by a personal account, to that account. A further input, `telemetry-public: true`, lists a public repository: anyone can
  see its page, and it counts in the public totals. The collector honours this input only when the
  token's `repository_visibility` claim is `public`.

The unlisted line counts `counts` repositories only. A `dashboard` repository that isn't listed
(private, or public without `telemetry-public`) is in neither the line nor the public totals.

**v1 has exactly two aggregations:** (a) all listed public repositories, the public page; (b) per org,
over that org's own repositories, visible only to its members ("all FalkorDB private repos"). No
team dimension and no cross-org views. A team input can come later.

**Never sent, at any level:** source code, file paths, function names, branch names, commit
messages, people's names, logins or emails. The one exception is a miss at `dashboard`: its record
carries the missed test ids (section 7), and a test id holds the test's file path and name. The
parameter label of a parametrized case (`[...]`) is cut off before sending: it can hold any value
(an email, a code snippet). For anything else a page links to the GitHub run or PR, so GitHub enforces access and
we store no further detail. The payload is printed in the job log before sending, so anyone can see
exactly what left. No ids are hashed: a hash means nothing on a page and only looks anonymous.
One exception the data-use page states: a repository owned by a personal account has the owner's
login in its display name (`owner/repo`). That name is public on GitHub, and the owner opted in.

**2. Keys.** The collector reads identity from the OIDC token's claims and ignores any identity the
payload claims. At `dashboard`, records are keyed by `repository_id`, which is numeric, so renames and
transfers don't split history. `repository_owner_id` is kept as the repository's current owner,
updated by each event, for the org grouping and access. At `counts`, the collector stores an
**opaque internal key** in place of the repository: a random id assigned the first time it sees a
`repository_id`, in a mapping table that is never displayed or exported. The key is needed for two
things only: counting distinct unlisted repositories, and deleting a repository's records on request.
We still see the repository while verifying the token, and the data-use page says so.

A **run** is keyed by the token's `run_id` plus `run_attempt`, and the steps of one job by
`run_nonce`. A re-run replaces the earlier attempt: the latest attempt wins, so a run counts once
however often it is retried. At `counts` the collector applies the rule while ingesting and keeps
no run id.

**3. Transport: OpenTelemetry (OTLP/HTTP, JSON).** Each step sends one OTLP **log record (event)**,
not metrics: a run carries high-cardinality values (PR number) that would break a metrics backend.
The counters (tests selected, seconds saved) are derived on the server side. `telemetry-endpoint`
(default: our collector, `https://tia-telemetry.falkordb.com`) and `telemetry-headers` let a team send the same events to its own OTel
collector instead, with no change to the schema.

**4. Auth: GitHub OIDC.** The job needs `id-token: write`. The action requests a token with audience
= the endpoint's origin. No token (a fork's pull request, or a missing permission) means nothing is
sent, with one log line and no unauthenticated fallback. GitLab later, via its `id_tokens:` keyword
(the replacement for `CI_JOB_JWT`).

**5. Never harm CI.** There is one attempt with a 2-second budget that includes the token request,
and no retries. The steps use `continue-on-error`, and nothing in telemetry can change the selection,
the exit code or the outputs. The steps run only when `telemetry` is not `off`.

**The collector's own rules.** It rejects an event whose `time` is more than 2 days from its own
clock (no backdated or future data). A `run_url` inside a miss record is accepted only when it is a
run of the token's own repository; otherwise it becomes this run's URL. A repository page answers
403 both when the repository is unknown and when the viewer may not see it, so a page never reveals
that a repository reports.

**6. Events.** Three events, one per step:

- `auryn.tia.selection`: the main step, on every run (PR, merge queue, push recording, schedule).
- `auryn.tia.tests`: a new `FalkorDB/auryn-test-impact/report` step after the test step
  (`if: always()`, input `junit:` glob). JUnit XML is the standard format every supported runner
  writes. Without this step the test-outcome fields stay empty.
- `auryn.tia.check`: the post-merge safety check (section 7). It runs on default-branch pushes and
  scheduled full runs.

The two steps of one job are joined by a random `run_nonce`, which the main step writes to
`$RUNNER_TEMP`.

**7. The safety check: "checked" and "miss".** A miss is a skipped test that would have failed.

- *Persisting the selection.* With telemetry on, a PR (or merge queue) run uploads the artifact
  `auryn-tia-selection-<pr>`, kept 30 days. It holds the head SHA, the graph commit, `run_all`, the
  selected test ids, the known test ids, and the ids that were failing then. It goes in an artifact,
  not the cache or the comment marker. A pull request's cache entries can't be read from the default
  branch. The comment is capped in size and doesn't exist on forks. An artifact can be listed from
  any run, with `actions: read`.
- *Full-suite result R at commit C.* Either the action's own full recording (every test's pass/fail
  is already in the graph as `last_failed`), or the report step's JUnit on a push. R counts as full
  only if it covers at least 90% of the graph's known tests. Otherwise no check runs.
- *PRs to check:* those merged between the last checked commit and C. They come from
  `git log --first-parent` plus GitHub's commit→PR API. The last checked commit, and the candidates
  waiting for the next full result, are kept in a cache entry of the check's own,
  `auryn-tia-check-<sha>-<run>` (restored by its prefix). Not in the graph's entry, which the main step
  saves before the report step runs.
  For each PR, the action takes the artifact whose head SHA is the PR's merged head (or its merge
  queue run). A PR without one is reported as **unchecked**, never as safe. A run-all PR is checked,
  with no possible miss.
- *Candidate miss:* a test T that fails in R, was known to the PR's selection but not selected,
  wasn't failing then, and whose PR wasn't run-all. It is **confirmed** when T fails again in the next
  full result, or when the runner's own rerun failed too (JUnit `rerunFailure`). If T passes in the
  next full result, it is **flaky**: the check that sees it pass sends the record again with status
  `flaky`, and it isn't counted as a miss. Until either happens it is a `candidate`. When one full run
  covers several merges (a nightly run), the miss is counted once and linked to every PR in the
  window that skipped T.
- *What is sent:* at `dashboard`, a miss record holds the PR number, the URL of the post-merge run
  that found it, the number of missed tests, and the **missed test ids themselves** (without parameter labels), shown only on
  the repository page (org members only, or public if listed). A miss is rare and has to be
  actionable: without the names nobody can act on it. At `counts`, only the counts are sent.

**8. Author type, not author.** `agent` when the PR's author has `type: Bot` with a known agent app
login (Copilot coding agent, Codex, Devin…), when the head commit has a `Co-authored-by` trailer of
a known agent, or when the branch has a known agent prefix (`copilot/`, `codex/`, `claude/`,
`cursor/`). `bot` for dependency bots (Dependabot, Renovate). `person` otherwise. The marker list is
versioned in the action. Only the category is sent, never the login or the marker that matched.

**9. Hosting: Railway, one small collector service plus managed Postgres**, in the project that
already serves code-graph.falkordb.com: one bill, TLS and a custom domain built in, and a load of
about one event per CI step. The collector and the UI live in the private repository
`FalkorDB/auryn-tia-telemetry` and are served at `https://tia-telemetry.falkordb.com`; the OIDC
audience is that origin. Why not a hosted observability vendor: identified data would sit with a
third party, we would still need our own per-org access control, and the UI needs plain SQL
aggregations. Sign-in to the UI uses a **GitHub App** with read-only `metadata` and `members`
permissions, not an OAuth app, whose private-repository scope also grants write. An org (or a personal
account, for its own repositories) installs the app to open its pages: its consent on the viewing side, as `telemetry: dashboard` is on the sending
side. Visibility and owner are a snapshot of the last event, so each page load of a non-public page
first re-reads the repository's current visibility and owner through the App, and refuses if either
changed. Each page load checks, with the viewer's token, that the viewer is a member of the owning org or is
the owning personal account.

**Savings** are counted net of Auryn's own time: each run's `selection_s`, and the `recording_s`
of the default branch's push recordings, which are subtracted from the repository's total.

**10. Data handling.** A public data-use page (`https://tia-telemetry.falkordb.com/data-use`) lists
every field below and what we do with it. We
keep records 13 months, so a month can be compared with the same month a year before. Deletion: an org admin
deletes the org's data from the UI's Setup page, or by an email to info@falkordb.com (the contact
for any question about the data). A repository's `counts`
records are found through its internal key and deleted too. We hold no personal data beyond the
owner's login in a personal repository's display name (section 1). A PR number of a
private repository is shown only to the org's members.

## Payload schema (v1)

C = sent at `counts`, D = only at `dashboard`. Token = taken from verified OIDC claims, not the payload.

| Field | Type | Example | Level |
|---|---|---|---|
| **Every event** | | | |
| `schema` | int | `1` | C |
| `event` | enum | `auryn.tia.selection` | C |
| `time` | date / timestamp | C `2026-12-27`, D `2026-12-27T10:14:03Z` | C |
| `action_version`, `auryn_version` | string | `1.4.0`, `1.9.11` | C |
| `ci_event` | enum `pull_request` `merge_group` `push` `schedule` `workflow_dispatch` | `pull_request` | C |
| `platform` | enum `github` (`gitlab` later) | `github` | C |
| `languages`, `runners` | string[] (plugin and runner kinds) | `["python"]`, `["pytest"]` | C |
| `run_nonce` | uuid, random per job | `6f1c…` | C |
| `repo_key` | opaque internal key, assigned and kept by the collector, never displayed | (internal) | C, token |
| `repository_id`, `repository_owner_id` | int | `1029384756`, `140045` | D, token |
| `repository`, `visibility` | string, display only | `falkordb/auryn`, `private` | D, token |
| `run_url` | URL built from the `run_id` claim, the link-out for detail | `https://github.com/…/actions/runs/123` | D, token |
| `run_id`, `run_attempt` | int, the run's key (latest attempt wins); not stored at `counts` | `123`, `2` | D, token |
| `listed` | bool (`telemetry-public`, public repos only) | `false` | D |
| **`auryn.tia.selection`** | | | |
| `tests_known`, `tests_selected` | int | `1240`, `186` | C |
| `run_all` | bool | `false` | C |
| `run_all_reason` | enum `build_file` `shared_code` `reach_threshold` `no_recording` `list_too_long` `full_recording` | `null` | C |
| `est_full_s`, `est_selected_s` | float (sum of recorded test times) | `2400.0`, `310.5` | C |
| `selection_s`, `recording_s` | float | `4.2`, `null` | C |
| `graph_nodes`, `graph_edges` | int | `48210`, `190334` | C |
| `changed_functions`, `uncovered_changed_functions` | int | `7`, `1` | C |
| `pr_number` | int | `1243` | D |
| `author_type` | enum `agent` `person` `bot` | `agent` | D |
| **`auryn.tia.tests`** (report step) | | | |
| `tests_run`, `tests_failed` | int (from JUnit) | `186`, `1` | C |
| `test_step_s`, `job_wall_s`, `setup_s` | float | `290.1`, `512.0`, `180.0` | C |
| `workers` | int (input, default 1) | `2` | C |
| **`auryn.tia.check`** | | | |
| `prs_checked`, `prs_unchecked`, `misses`, `misses_confirmed`, `misses_flaky` | int | `3`, `0`, `1`, `0`, `0` | C |
| `checked_prs`, `unchecked_prs` | int[] | `[1241, 1242, 1243]`, `[]` | D |
| `miss_records` | `{pr, run_url, missed, test_ids, status}`[], status enum `candidate` `confirmed` `flaky` | `[{1243, "…/runs/456", 1, ["tests/test_rank.py::test_tie_break"], "candidate"}]` | D |

"Failures caught" on a PR is `tests_failed` of its `tests` event. "Merged" is a PR's appearance in a
check, whether checked or unchecked.

## Rollout

**Phased: public repositories first.** Phase 1 accepts public repositories only. The collector runs
with `PUBLIC_ONLY` (its production default): an event whose token's `repository_visibility` isn't
`public` answers 403 and nothing of it is stored, not even counts. There is no sign-in and no org
page, so no GitHub App yet. In a private or internal repository the action logs one notice and sends
nothing (no token request), unless `telemetry-endpoint` names the team's own collector. Phase 1
serves only listed public repositories (`telemetry-public: true`) and the public totals: a
`dashboard` repository without it has its records kept but no page until phase 2, since public
visibility alone isn't consent to publish. A repository that goes private is unlisted when its next
event arrives (refused, nothing stored) or on its deletion request. Phase 2
adds private repositories: the GitHub App sign-in and org pages of section 9, enabled by a flag
(`PUBLIC_ONLY=0`) plus the App, with the data-use page updated first. The private-mode code ships
in phase 1, switched off.

1. The action ships `telemetry`, the report step and the selection artifact as **beta**, and they
   print the payload with no endpoint set.
2. The collector goes up on Railway at `tia-telemetry.falkordb.com`, and the savings UI is wired to real data, replacing its sample
   data.
3. Our own repositories and our upstream forks turn on `dashboard`. This retires today's scraping
   scripts.
4. Then the README invites users, with the data-use page linked next to the input.

## Consequences

- An org sees its own savings and safety record without us reading its logs.
- The miss rate is measured instead of claimed, and an unchecked PR is shown as unchecked.
- With telemetry on, the action needs `id-token: write` and `actions: read`, and stores one small
  artifact per PR.
- The schema is a public promise. Adding a field means a new `schema` version and an update of the
  data-use page before any action release sends it.
