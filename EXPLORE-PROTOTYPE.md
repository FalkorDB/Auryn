# Explore prototype: `ask` answers with the code itself

Branch `proto/explore-answers`, cut from `proto/united-agent-surface` (de9ca31). The united branch
is left as it was for Naseem's run.

## How to test it

Install the branch the way you install Auryn, then run `auryn install`. Explore is this branch's
**default** surface, so nothing else is needed:

- the MCP server advertises one tool, `ask`, and its answers carry the source;
- the session hooks and the installed skill use the explore wording.

To run the united branch's behaviour from the same install (for an A/B), set
`AURYN_SURFACE=combined` in the MCP server's env and in the hooks' env; `auryn install` run with it
set installs the old skill. The tool is registered with `alwaysLoad` (as on main), which this design
assumes: one small tool, loaded up front, no ToolSearch step.

## Why

codegraph (colbymchenry/codegraph, 79k stars) gets the agent to stop grepping because its single
tool returns the **verbatim, line-numbered source** of the code a question needs, in the shape Read
gives. The agent treats that as already read and edits from it. In its README benchmark the agent
opened zero files on all 7 repos. Auryn's answers name the right symbols and call lines, but carry
no code, so the agent still opens files. In our debrief round, 61% of agents said "text search was
enough".

## What it does

A fourth agent surface, `AURYN_SURFACE=explore`, the default on this branch:

- **One tool.** The server advertises `ask` only: 1 tool, 1,634 chars of instructions + schema,
  against 11 tools and 9,752 chars on the combined surface. `AURYN_MCP_TOOLS=agent|all` brings the
  others back.
- **The answer is the code.** `ask` returns the compact map it returns today (capped at ~4K chars),
  then the source:

  | Question | Source returned |
  |---|---|
  | A symbol, or "how does X work" | X, any other symbols named in the question, then X's callees in call order |
  | Who calls X / what breaks if X changes / which endpoints reach X | X, then each caller cut to its first line plus ±2 lines around each call |
  | What X calls, or trace X | X, then its callees' bodies (trace goes two hops) |
  | Path from A to B | Each step cut to its call into the next, then B's body |
  | An ambiguous name | Each of its definitions |
  | A file, or a module named alone | The file's symbols, then the file, numbered |
  | Plain English that names no symbol | The symbols whose name, path and doc share the most of the question's words |

- **Checked against disk.** Every piece is compared with the file. Shown lines are always the disk's
  text. If a file changed since the last sync, its source is left out and a `⚠` line tells the agent
  to Read it. A file missing from disk is shown from the graph's copy and labelled.
- **Sized like codegraph.** The default budget is 4,500 tokens (~18K chars), with a hard cap of
  24K chars. Above ~25K chars, Claude Code moves a tool result into a file the agent has to Read
  back. The main symbol is shown whole when it fits in half the room; other bodies are capped at
  40 lines, and long classes are shown as an outline.
- **Instructions and hooks** say: call `ask` before Grep, Glob or Read; treat its source as read;
  don't re-check with grep; don't hand the lookup to a sub-agent.

## Files

| File | Change |
|---|---|
| `core/explore.py` | New: piece selection, disk check, lexical matcher, rendering |
| `core/ask.py` | `ask()` split into `route()` (the plan) and `answer()` (the text); its output is unchanged |
| `core/surface.py` | Adds the `explore` surface |
| `mcp/server.py` | Explore instructions, the `one` tool profile, explore `ask` |
| `core/session_hook.py`, `core/nudge_hook.py` | Explore wording |
| `tests/core/test_explore.py`, `tests/mcp/test_surface.py` | 20 new tests |

## Offline measurements

Measured on the study graphs (`ux-bench/united/sandbox-home`, clones in `ux-bench/ws-study/q`) with
`auryn-proto/benchmarks/answer_size/probe.py`. Old is the combined surface's `ask`; new is explore.
No `⚠` lines appeared.

| Repo | Question | Old chars | New chars | Files with source | Source lines |
|---|---|--:|--:|--:|--:|
| GraphRAG-SDK | who calls sanitize_cypher_label | 5,970 | 16,995 | 5 | 135 |
| GraphRAG-SDK | how does GraphRAG.completion work | 1,223 | 9,457 | 2 | 158 |
| GraphRAG-SDK | what does GraphRAG.completion call | 423 | 2,956 | 2 | 40 |
| GraphRAG-SDK | what breaks if sanitize_cypher_label changes | 4,586 | 17,128 | 5 | 132 |
| GraphRAG-SDK | utils/cypher.py | 1,094 | 2,658 | 1 | 54 |
| GraphRAG-SDK | how is the cypher query generated and validated during retrieval | 213 | 6,759 | 2 | 124 |
| QueryWeaver | which endpoints reach run_completion | 2,830 | 5,084 | 5 | 42 |
| QueryWeaver | who calls refresh_graph_schema (3 definitions) | 623 | 7,908 | 4 | 141 |
| QueryWeaver | how does run_completion work | 903 | 1,702 | 1 | 18 |
| QueryWeaver | path from refresh_graph_schema to run_completion | 354 | 1,153 | 1 | 18 |

- On the plain-English question, the old `ask` resolved the word "cypher" to a module and returned
  nothing useful. The new one finds `validate_cypher`, `generate_cypher` and
  `execute_cypher_retrieval` and returns their code.
- Answers are 2–10x bigger. That's the point (they replace Reads), but it's also codegraph's own
  caveat: more text stays in context over a long session.

## Tests

- Full suite through the sandboxed `suite.sh`, on the final code: **2,057 passed, 0 failed**
  (17 skipped, 4 xfailed).

## Known gaps

- **Edited files lose their source.** Auryn resyncs on git hooks, not on save, so a file the agent
  just edited is flagged `⚠` until the next sync. codegraph has a file watcher for this.
- **Path questions can resolve the wrong symbol.** In "path from refresh_graph_schema to
  run_completion", the first name is ambiguous, so the router resolves the word "path" instead.
  This is pre-existing `ask` routing and gives the same result on the combined surface.
- **Only checked on Python graphs.** The disk check relies on `source` + `line_start`. Nodes without
  a line number (e.g. the fast C# ingestor) show no source.
- **The lexical matcher is crude:** suffix stemming, and name and doc words only.
- **Default only on this branch.** `combined` stays the default everywhere else; the test suite
  pins `combined` (tests/conftest.py) except where a test sets the surface itself.

## Agent A/B (29 Nov)

**Setup.** ux-bench harness, arm **S** = explore vs arm **A** = plain, run side by side on the same
day.

- **Tasks:** four from the study, in `harness/tasks-explore.json`:
  - QH2: a trace (QueryWeaver, small repo);
  - GR1: callers (GraphRAG-SDK);
  - GR2: a "walk me through `GraphRAG.completion()`" (GraphRAG-SDK);
  - DJL1: a lookup (Django, large repo).
- **Runs:** Opus 5.5 + Sonnet 5.5, 3 reps each: 48 runs, all successful, graded by the Opus judge.
- **Arm S setup:** this worktree's venv serves the study install's graphs (`HOME=united/sandbox-home`,
  `AURYN_SURFACE=explore`) in the `ws-study/q` clones. The one tool is loaded up front, the session
  hooks are on, and the skill is `ws-study/plugin-explore`.
- **Results:** `ux-bench/results/explore-ab-20261129-124322` (`explore-analysis.txt`/`.json`).
- **Spend:** agents $8.62 (plain $4.84, explore $3.79), judge $2.33.

Mean per-pair change, S vs A, with the bootstrap 95% interval; * = the interval excludes zero:

| | Pairs | Cost | Time | Tokens | File calls | Score |
|---|--:|---|---|---|---|---|
| **All** | 24 | −9.4% (−26.7..+14.9) | −10.8% (−22.1..+2.3) | −0.6% | **−75.9%*** | +0.01 (0..+0.03) |
| QH2 trace | 6 | **−21.2%*** | −11.3% | −5.6% | **−54.1%*** | 0 |
| GR1 callers | 6 | **−46.8%*** | **−37.2%*** | **−20.8%*** | **−86.0%*** | +0.03 |
| GR2 walk-through | 6 | **−10.5%*** | −2.6% | **+17.2%*** | **−63.6%*** | +0.01 |
| DJL1 lookup | 6 | +40.9% (−5..+120) | +8.0% | +6.7% | **−100%*** | 0 |
| Opus | 12 | **−14.4%*** | −6.1% | +1.1% | **−71.6%*** | 0 |
| Sonnet | 12 | −4.4% | −15.4% | −2.4% | **−80.3%*** | +0.02 |

- **Graph use:** 24 of 24 runs called `ask`, 54 calls in all, averaging 9,348 chars per answer.
- **Accuracy:** at the ceiling in both arms (plain 0.968, explore 0.978).
- **File calls fell by three quarters.** The cost saving is real on callers and traces, not
  significant overall.
- **Lookups:** DJL1 is tiny in dollars (plain $0.025 a run, explore $0.031). Its loss shrank from
  the study's significant +53–58% cost and +72–102% time to a non-significant +41% and +8%.
- **For context only** (a different day, the same four tasks, 2 reps): the earlier arms Q and F cut
  cost by 6% and file calls by 16% and 27%. Explore cuts file calls by 76%.
- **What agents still read after `ask`:**
  - 32 Reads were in files the answer covered, but mostly other lines (20 overlapped the shown
    lines in part; none was mostly lines already shown);
  - 14 were in files no answer covered.

  Agents were fetching code the answer left out, not re-checking it.
- **Wasted step:** 12 of 24 runs spent a turn on ToolSearch, because the hook and skill say "if
  it's deferred, load it" even though the tool was already loaded.

## Round 2 (29 Nov): fixes, then the same A/B again

**Fixes,** each found in the round-1 transcripts. Code is snapshotted in the results folder,
`code-r1/` and `code-r2/`.

1. **No ToolSearch step on the explore surface.** The session rule, nudges and skill no longer
   mention it; the tool is loaded up front.
2. **Disk check knows ingestors store a definition from its start column.** The stored first line
   can be the end of the disk line (TypeScript `({` vs `const ChatInterface = ({`), and the last
   line its start. Round 1 wrongly flagged every `.tsx` file as changed.
3. **Left-over budget brings cut bodies back whole,** most relevant first. Round-1 agents Read
   exactly the lines an answer left out (for example `GraphRAG.__init__` L362-427).
4. **Routing tries code-like names before capitalised words, and skips names found only outside
   the graph.** Round 1 traced `psycopg2.sql.SQL` for a question that said "SQL" and named
   `execute_destructive_operation`. Other symbols are pulled into an answer only for code-like
   names, never plain words like `strategy`.

Full suite: 2,063 passed, 0 failed. Results:
`ux-bench/results/explore-ab-r2-20261129-133755` (`explore-analysis.txt` has both rounds).

| S vs A | Round 1 | Round 2 |
|---|---|---|
| Cost, all | −9.4% (−26.7..+14.9) | +5.7% (−19.4..+36.7) |
| Time, all | −10.8% (−22.1..+2.3) | **−14.2%*** (−21.4..−7.1) |
| Tokens, all | −0.6% | −13.3% (−25.4..+0.4) |
| File calls, all | **−75.9%*** | **−76.4%*** |
| Score, all | +0.01 | +0.005 |
| QH2 trace cost | **−21.2%*** | **−30.4%*** (time −27%*, score **−0.048***) |
| GR1 callers cost | **−46.8%*** | −13.4% (time −19%*) |
| GR2 walk-through cost | **−10.5%*** (tokens +17%*) | **−16.7%*** (time −7.6%*) |
| DJL1 lookup cost | +40.9% | **+83.3%*** (tokens −19.6%*) |
| Runs with a ToolSearch turn | 12 of 24 | **0 of 24** |
| Re-check rate after `ask` | 0.76 | 0.62 |
| Spend: plain / explore / judge | $4.84 / $3.79 / $2.33 | $5.40 / $4.31 / $2.36 |

**What the fixes did:**
- The ToolSearch turn and the false `.tsx` flags are gone.
- Traces and the walk-through got cheaper, and time is now significantly down overall.

**What got worse:**
- **GR1 callers.** In round 2 the three Opus runs called `ask` without a budget. The default
  4,500 tokens lists only ~20 of the 33 callers in the map ("+13 more"), so they asked again and
  grepped for the rest: 6 turns instead of 4, $0.18 instead of $0.11. Round-1 Opus runs had passed
  `budget=8000`.
- **DJL1 lookup.** It costs about one cent more a run ($0.036 vs $0.025), on runs of a few cents.
  That's enough to swing the per-pair mean.
- **QH2 trace accuracy.** Two of six explore answers were judged partial on two facts (how the
  frontend component and service connect, and that the refresh deletes the graph). Nothing was
  wrong, but detail was thinner.

**Next fix this points to:** for callers / impact / endpoints questions, the complete list is the
answer. Give the map the room it needs for every caller before spending budget on source windows.

## Round 3 (29 Nov): complete lists, then the same A/B again

**Fix.** For list questions (who calls / what reaches / which endpoints) the map may take up to 60%
of the budget (`_LIST_SHARE`), so the list is complete before any source. At the default budget,
the GraphRAG-SDK "who calls `sanitize_cypher_label`" answer now lists all 33 callers (round 2:
~20 plus "+13 more") and the code of 12, in 17K chars. Full suite: 2,064 passed, 0 failed.
Results: `ux-bench/results/explore-ab-r3-20261129-140729` (`explore-analysis.txt` has all three
rounds; code in `code-r3/`).

| S vs A (round 3) | Pairs | Cost | Time | Tokens | File calls | Score |
|---|--:|---|---|---|---|---|
| **All** | 24 | **−26.1%*** (−35.7..−14.5) | **−16.1%*** | **−25.6%*** | **−82.5%*** | +0.011 (−0.017..+0.042) |
| QH2 trace | 6 | **−27.0%*** | **−21.6%*** | −14.6% | **−65.1%*** | −0.012 |
| GR1 callers | 6 | **−51.8%*** | **−40.5%*** | **−31.7%*** | **−83.2%*** | +0.056 |
| GR2 walk-through | 6 | **−24.8%*** | **−13.1%*** | −18.9% | **−81.7%*** | 0 |
| DJL1 lookup | 6 | −0.8% | +10.9% | **−37.1%*** | **−100%*** | 0 |
| Opus | 12 | **−21.0%*** | **−15.7%*** | **−25.5%*** | **−81.6%*** | −0.02 |
| Sonnet | 12 | **−31.2%*** | **−16.5%*** | **−25.6%*** | **−83.4%*** | +0.042 |

- **Spend:** plain $4.97, explore $3.30, judge $2.35.
- **Agent behaviour:** 51 `ask` calls, 12,926 chars per answer on average, re-check rate 0.59.
  No ToolSearch turns and no false `⚠`.

**Caveat: rounds vary a lot.** The overall cost change went −9% → +6% → −26% over three rounds of
24 pairs, while the code changed only in places. DJL1 swung from +83%* to −1% with no change that
touches lookups. So round 3 is one good round, not yet a settled number: a repeat of round 3's
code would show how much of the −26% holds.

## Round 3 repeated (29 Nov): the result holds

Same code (checked against `code-r3/`), same skill, same repo commits, same 48 runs. Results:
`ux-bench/results/explore-ab-r3b-20261129-144019` (`explore-analysis.txt` has round 3, the repeat
and both pooled). Spend: plain $5.02, explore $3.38, judge $2.35.

| S vs A | Round 3 | Repeat | **Pooled, 48 pairs** |
|---|---|---|---|
| Cost | −26.1%* | −28.6%* | **−27.4%*** (−34.4..−20.0) |
| Time | −16.1%* | −15.7%* | **−15.9%*** (−21.6..−9.9) |
| Tokens | −25.6%* | −26.5%* | **−26.0%*** (−30.6..−20.9) |
| File calls | −82.5%* | −78.6%* | **−80.6%*** (−85.3..−75.4) |
| Score | +0.011 | +0.025 | **+0.018** (−0.005..+0.042) |

Pooled, by task and model (12 pairs per task, 24 per model):
- **GR1 callers:** cost −51.8%*, time −38.7%*.
- **GR2 walk-through:** cost −25.6%*, time −15.3%*.
- **QH2 trace:** cost −26.2%*, time −19.0%*, score −0.012 (not significant).
- **DJL1 lookup:** cost −5.9% (not significant), time **+9.4%*** (slightly slower), tokens −37%*.
- **By model:** Opus cost −23.4%*, Sonnet −31.4%* (Sonnet score +0.039*).

The two runs of the same code agree within 3 points on every headline. The swings across rounds
1–3 came from the code changes (round 1's ToolSearch turn and false `.tsx` flags; round 2's cut
caller lists), not from noise. These numbers cover four questions on QueryWeaver, GraphRAG-SDK and
Django only, with accuracy near the ceiling.

**Follow-ups this suggests (round 1):**
- Drop the ToolSearch line when the tool is loaded up front.
- For walk-through questions, include more of the flow (two-hop callees, the strategy or dispatch
  target), since that's what agents read next.
- Accuracy is at the ceiling on these tasks, so harder ones are needed before anyone claims an
  accuracy effect.
