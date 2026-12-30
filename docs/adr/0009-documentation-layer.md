# ADR 0009 — The documentation layer: docs in the code graph

Status: **Accepted.** Date: 2026-12-08 (proposed 2026-12-03).

Builds on ADR 0004 (external references as upgradable placeholder nodes), ADR 0002/0005
(incremental resync), ADR 0006/0007 (a language plugin for structure plus a stitch for the join) and
the [cross-ingestor schema contract](../graph-model.md).

## Context

Auryn's graph holds the code: functions, classes, calls, types. The code says **what exists**. A
repo's docs say the rest:

- **how to use it**: examples with the imports, the order of calls, typical values;
- **what it means**: what each argument and setting is for;
- **how the parts connect**: design docs that tie a controller, a queue and a scheduler together,
  even where no call links them;
- **why** it is built this way;
- **which function a plain-English question is about**: people ask in their own words ("limit
  preemptions per hour"); the docs use the same words and name the code (`PreemptionLimit`).

An agent that uses Auryn leans on the graph and greps less. If the docs are not in the graph, the
agent loses them.

## Decision

### The graph model

| Element | What it is |
|---|---|
| `Document` | One per doc file (`docs://<project>/doc/<path>`) |
| `Section` | One per heading (`…/doc/<path>#<anchor>`), with its text in `doc` |
| `HAS_DOCUMENT` | Project → Document |
| `HAS_SECTION` | Document → Section, and Section → sub-Section by heading level |
| `LINKS_TO` | Document or Section → the doc or heading a relative link points at, or the code it names |
| `CodeRef` | A placeholder for a name the docs mark as code that the code does not define (a possible stale doc) |

One edge type carries everything a doc points at. Its `via` says how the target was written (`link`,
`code_span`, `import`); the edges into code also carry `provenance: docs-stitch`, as the stitch (below)
owns them, and a `resolution` saying how the name matched.

No LLM builds any of it: the same input gives the same graph, at no cost per run.

### Three steps

The same shape as the HTTP and ORM seams:

1. **Docs ingestor** (`docs`, an `auryn.languages` entry point built into `auryn-core`). It reads `.md`,
   `.markdown` and `.mdx` the way their renderers do, with pulldown-cmark (through pyromark, the
   CommonMark parser rustdoc uses). A small pre-pass turns MkDocs notes and tabs (`!!! note`,
   `=== "Tab"`) into the prose MkDocs renders.
   It emits Documents, Sections, `HAS_SECTION` and `LINKS_TO`, and stores on each Section the names it
   marks as code: inline code spans, imports in fenced code examples (Python `from a.b import C`,
   JS/TS `import { C } from "./mod"`; an import from a package names that package's code, so it is
   skipped) and links to source files. It never reads the code.
2. **Language ingestors** create every function, class, type and field, unchanged. *What kind of thing
   a name is always comes from the code, never from the doc.*
3. **Docs stitch** (an `auryn.enrichments` step, after all languages). Every recorded name becomes a
   placeholder `extern://doc/<project>/<name>` (`resolved: false`, ADR 0004's pattern), reconciled
   against the code of the same project:

| Matches in the code | Result |
|---|---|
| exactly one symbol | the `LINKS_TO` moves to it; the placeholder goes |
| 2–20 symbols | a `LINKS_TO` to each, marked `resolution: several` with the count |
| more than 20 | no link and no node; counted in the stitch log (`ambiguous`) |
| none, but under a library the code imports | no link and no node; counted (`external`) |
| none | placeholder stays, `reason: not_found` (a possible stale doc) |

Only the `not_found` placeholders are kept, as the stale-doc signal. The others would say nothing an
agent acts on and grow the graph and the stitch's writes; the log keeps their counts.

Matching rules:

- A bare name must look like code: a call (`ingest()`), or 4+ characters with `_` or a capital.
  Plain words in backticks (`kind`, `origin`) and bare dunders (`__init__`) get no placeholder.
- A qualified name (`Ledger.post`) matches the symbol whose qualified name or container chain ends
  with it; fields, properties and enum members match only this way.
- A lower-case owner is read as a variable of that type: `request.form` → `Request.form`.
- Exported constants match bare names where the language's ingestor records them (Go feature gates, a
  Rust `MAX_RETRIES`); so do C and C++ macros (`` `MAX_PATH` ``). A bare name that only a field, a
  module or an unexported constant has is held back (`kind_off`), not `not_found`: the code exists.
- The Python and TypeScript ingestors make no node of a module's constant, so nothing links to one. A
  name in capitals (or `__version__`) under a Python module of the project (`app.core.MAX_RETRIES`,
  `from app.core import MAX_RETRIES`) is held back too.
- An import matches by its full path. When that names nothing and its top module is one of the
  project's own packages, it falls back to its last name, but only to a symbol inside the module it
  is imported from: `from pkg import Name` finds a re-exported `pkg.sub.Name`, never a `Name`
  elsewhere in the project, and `from typing import get_origin` never finds the project's own
  `get_origin` just because the project also has a `typing` module.
- A JS/TS import links to the symbol its module defines and exports in one statement, at the top level.
  The module is the first file there is, as TypeScript looks for it (`./store.js` is `store.ts`, `./ui`
  may be `ui/index.ts`). Any other JS/TS import is held back, never `not_found`. The graph doesn't keep
  the rest of what a module exports (constants, `export { Button }`, re-exports, CommonJS), nor every
  file an import can name (a path alias such as `@/ui`, a `.vue` or `.json` file, one the ingest skips).
  And an example's own files (`./app/store`) are most often made up.
- A link with a line fragment (`billing.py#L40`) mentions the innermost symbol on that line. A range
  (`#L40-L52`) mentions the innermost symbol holding all of it, or the file when no one symbol does.
  The line of a macro, a constant or a field mentions that one where the graph has its lines and its
  file: C and C++ macros and fields, Go and Rust constants and fields, Java fields. In the other
  languages, and on a line that declares several, it mentions the type around them, or the file.

### Which links are on by default

Two kinds of mention point at the wrong symbol too often to link by default:

- **a bare name** (`Backup` in a doc about a Kubernetes resource the project also models as a type);
- **a name several symbols share**.

They link to nothing and leave no node (`kind_off` in the stitch log); `AURYN_DOC_LINKS=all` links
them as the table above says. Like `AURYN_DOC_COPIES` below, it must be set for every sync, a git hook's
and the MCP server's included (in your shell profile, say, not for one command): each sync builds the layer
its own settings ask for, so one without it takes those links away again. The rest link when they match one symbol: paths and links to code files, qualified names, a variable's member
and imports.

The cut is measured, not guessed. Blind judges (who saw the passage and the linked code, never the
kind) checked 580 links sampled from six repos, about 100 per kind; a kind stays on when its precision
is within 0.05 of the exact links':

| Kind | Right | Default |
|---|---|---|
| link or path to a code file | 100 of 100 | on |
| qualified name (`Ledger.post`) | 96 of 100 | on |
| variable member (`request.form`) | 95 of 99 | on |
| import in a code example | 74 of 78; after the import fix, 121 of 121 on six repos not used to design it | on |
| bare name | 88 of 100 | off |
| name several symbols share | 26 of 100 | off |

The bare names that missed name another system's thing (a Kubernetes kind, a Helm key) that the
project also has a symbol for.

### Which docs are read

A project often ships its docs in several languages (`docs/zh-CN/`, `README.ja.md`). The
translations name the same code as the main docs, so they only repeat links, in a language the agent
does not search in. A doc under a folder named with a non-English locale code (`docs/de/`, `zh-CN/`,
`pt_BR/`), or whose file name ends in one (`README.zh-CN.md`, `index.fr.md`), is left out. The path
alone decides, so a doc's status changes only when its path does. English and version folders
(`versioned_docs/version-1.2/`) are read. `AURYN_DOC_COPIES=keep` reads every translation too, while it
is set: a later sync without it leaves them out again.

### Sync with git

- A commit re-reads only the docs it changed, plus the docs that link into them (a target heading may
  have appeared or gone). The same change detection as code (ADR 0002): commit diffs and working-tree
  saves. The copy filter looks only at the changed paths. A commit that changes no doc lists nothing
  and reads nothing: only the stamp moves. A changed `AURYN_DOC_COPIES` reads every doc again, as a
  first sync does: a diff never lists the translations it adds or drops.
- The stitch re-reads only the docs a sync's changes reach. Each doc and section keeps a hidden,
  indexed list (`_resolution_refs`, as the code layers' resolutions keep): the names its code
  mentions looked up, the files of the code they could mean, and the file names of the paths it
  writes. The docs step records every path a sync changed, code too, on the docs `Project`. The
  stitch then reads the changed docs, plus the docs whose list holds a changed file, a changed file's
  name, or a name a changed file now defines, the packages it is in included. So a symbol added, removed
  or renamed re-reads only the docs that name it or code beside it. The list also holds the modules a doc's
  JS/TS imports name, so a doc is read again when such a module comes, goes or changes.
- It reads every doc again when the changed paths aren't known (a first sync, a full docs pass) or are
  more than 1,000, when a language was added (no path changes) or its sync didn't finish (its code may be
  anywhere), or when `AURYN_DOC_LINKS` or the stitch's own rules changed.
- A sync can also give a symbol a new id in a file that did not change: a new `__init__.py` renames the
  Python modules under it, and each C# sync writes the whole project again. So a doc that lost a link is
  read again. A name that starts to match only through such a change waits until its doc or that file
  changes.
- A name is a library's when it is under a module the code imports from outside the graph
  (`functools.partial`; Python, JavaScript/TypeScript and Swift record those), or when it is bare and a
  library defines it (`ContextVar`). A Python package the graph has code of is no library: when the code
  imports one missing module of it (a generated `app._version`), only names under that module count.
- Each doc keeps the names it writes that are a library's, so it is read again when the library comes or
  goes: an import added or dropped, or the fast pass of the commit after a deep one, which knows fewer of
  a library's functions.
- A deep pass changes the graph without a changed path: it finds more of the libraries' functions, and C#'s
  and Lean's writes symbols of its own. So every doc is read once when it finishes, in every language: a
  small cost next to the pass itself. The same goes for a parser upgrade, which reads a language again at
  the same commit.
- It writes only the edges and placeholders whose fingerprint changed: a sync with no relevant change
  writes none. On a graph with no docs it reads only that there are none.
- Docs first or code first ends in the same graph: every run resolves each name against the code as it
  is then, and a `not_found` placeholder links by itself when the code appears.
- A test walks commits forward, back and repeated, and checks the synced graph equals a full rebuild.

## What the agent gets

No new tool. With main's tool set:

| The agent has | It calls | It gets back |
|---|---|---|
| a name | `locate` | the code, and doc sections whose heading matches |
| a symbol | `related` (in) | the doc sections that mention it (heading, file, line) |
| a doc section | `related` (out) | the code it names (a name nothing defines comes back as a `not_found` placeholder), its sub-sections, the docs it links to |
| ids | `get_entities` | the section text |

## Consequences

- One new dependency, the standard Markdown parser: pyromark (`auryn-core`). One language package
  changes, by one edge: a Kotlin top-level function is `DEFINED_IN` its file, as PHP's are. Without it
  nothing in the graph says which file the function is in.
- The stitch reads only what a sync's changes reach. Two cases it doesn't see: a name that starts to
  match only through a symbol's new id in an unchanged file (see Sync), and a PL/SQL routine a commit
  adds, whose graph has no file to find it by. Such a name is linked only once the doc is read again (an
  edit, a change to code it names, a deep pass) or the graph is rebuilt. The same goes for the outermost
  of four or more nested packages one commit opens, in Kotlin, C# and PHP: the walk up from a symbol
  takes three levels.
- A doc that still names a renamed symbol keeps a `not_found` placeholder: stale docs become
  visible. Some marks are wrong, as the Python and TypeScript ingestors make no node of a module's value: a
  bare constant (`MAX_RETRIES` alone, with no module to tell it by), and an import of any Python value not
  written in capitals (`from app.main import app`, `Base = declarative_base()`).
- Projects in a shared graph may be named under one another (`app`, `app/library`), with one limit: a
  project named `app/doc` can't share a graph with `app`. Both own the ids under `docs://app/doc/`, so
  a full ingest of `app/doc` removes the docs of `app`. The same holds for code on main (`app/module`
  next to `app`, for Python). A name that holds `/doc/` (`acme/doc/tools`) is read as `acme`: that
  project's docs don't link to its code.

## Follow-ups, each its own PR

- **Doc-comment links**: the links inside a symbol's doc comment, in its language's own syntax
  (`{@link Foo#bar}`, `[Foo::bar]`, `<see cref="Foo"/>`), read with each language's standard doc
  parser and resolved from the documented symbol outward, as the doc tools do. With it, the changes to
  what the language ingestors store as `doc` (Python docstrings, kept indentation, Java constants and
  `@interface`, package docs).
- **reStructuredText**, read with docutils (Sphinx projects, `:ref:` labels).
- **`ask` over the docs** (`AURYN_MCP_TOOLS=explore`): an answer that quotes the doc sections a
  question's words or symbols match.

## Not decided here

- **Docs outside the repo** (a docs site, a design repo): resolving in the document's own project
  first, then in the other projects of the same graph, and reading published inventories
  (`objects.inv`, `llms.txt`).
- **Code names in plain prose**: headings, the rest of a code example, code-shaped words in text.
  Each new source would be judged the same way before it links by default.
- **A hub for shared names**: one edge to the name's placeholder and one from it to each candidate,
  instead of an edge to each.

## Options considered

| Option | Why not |
|---|---|
| Scan every code name in all doc text | Many English-word matches (`Request`, `run`, `get`); cost grows with every code name; a code change means re-scanning all docs |
| LLM extraction | Costs on every docs change, not the same on every run, and the code graph already knows the names |
| A separate edge type for doc → code (`MENTIONS`) | Two types for one relation, "this text points at that"; `via` already says how the target was written, and the target's label says whether it is a doc or code |
| Trained tagger (ARCLIN-style) | Needs labelled data per project |
| A hand-written Markdown reader | It misses what renderers accept (nested lists, MkDocs blocks); the standard parser reads what the writer sees |

## References

- B. Dagenais, M. Robillard, *Recovering traceability links between an API and its learning resources*, ICSE 2012 (RecoDoc). <https://www.cs.mcgill.ca/~martin/papers/icse2012b.pdf>
- P. Rigby, M. Robillard, *Discovering essential code elements in informal documentation*, ICSE 2013.
- A. Bacchelli, M. Lanza, R. Robbes, *Linking e-mails and source code artifacts*, ICSE 2010.
- Doxygen, *Automatic link generation*. <https://doxygen.nl/manual/autolink.html>
- Linux kernel, `Documentation/sphinx/automarkup.py`.
- Y. Huo et al., *ARCLIN: Automated API Mention Resolution for Unformatted Texts*, ICSE 2022. <https://arxiv.org/abs/2201.01459>
