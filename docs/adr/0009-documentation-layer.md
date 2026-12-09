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
| `Document` | One per doc file (`markdown://<project>/doc/<path>`) |
| `Section` | One per heading (`…/doc/<path>#<anchor>`), with its text in `doc` |
| `HAS_DOCUMENT` | Project → Document |
| `HAS_SECTION` | Document → Section, and Section → sub-Section by heading level |
| `LINKS_TO` | Document or Section → the doc or heading a relative link points at |
| `MENTIONS` | Document or Section → the code it names; a symbol → the code its doc comment links to (`via: doc_link`) |
| `CodeRef` | A placeholder for a name the docs mark as code that is not (yet) linked |

No LLM builds any of it: the same input gives the same graph, at no cost per run.

### Three steps

The same shape as the HTTP and ORM seams:

1. **Docs ingestor** (`auryn-markdown`, an `auryn.languages` plugin). Standard parsers read `.md`,
   `.markdown`, `.mdx` and `.rst` the way their renderers do: pulldown-cmark (through pyromark, the CommonMark parser
   rustdoc uses) for Markdown and docutils (the reST parser Sphinx builds on) for reStructuredText. A
   small pre-pass turns MkDocs notes and tabs (`!!! note`, `=== "Tab"`) into the prose MkDocs renders.
   It emits Documents, Sections, `HAS_SECTION` and `LINKS_TO`, and stores on each Section the names it
   marks as code: inline code spans, imports in fenced code examples (Python `from a.b import C`,
   JS/TS `import { C } from "./mod"`; an import from a package names that package's code, so it is
   skipped) and links to source files. It never reads the code.
2. **Language ingestors** create every function, class, type and field, and store each symbol's doc
   comment links next to its `doc` (see "Doc comments"). *What kind of thing a name is always comes
   from the code, never from the doc.*
3. **Docs stitch** (an `auryn.enrichments` step, after all languages). Every recorded name becomes a
   placeholder `extern://doc/<project>/<name>` (`resolved: false`, ADR 0004's pattern), reconciled
   against the code of the same project:

| Matches in the code | Result |
|---|---|
| exactly one symbol | `MENTIONS` moves to it; the placeholder goes |
| 2–20 symbols | a `MENTIONS` to each, marked `resolution: several` with the count |
| more than 20 | placeholder stays, `reason: ambiguous` |
| none, but under a library the code imports | placeholder stays, `reason: external` |
| none | placeholder stays, `reason: not_found` (a possible stale doc) |

Matching rules:

- A bare name must look like code: a call (`ingest()`), or 4+ characters with `_` or a capital.
  Plain words in backticks (`kind`, `origin`) and bare dunders (`__init__`) get no placeholder.
- A qualified name (`Ledger.post`) matches the symbol whose qualified name or container chain ends
  with it; fields, properties and enum members match only this way.
- A lower-case owner is read as a variable of that type: `request.form` → `Request.form`.
- Exported constants (Go feature gates, `MAX_RETRIES`) match bare names; so do C and C++ macros
  (`` `MAX_PATH` ``, `` :c:macro:`MAX_PATH` ``).
- An import matches by its full path. When that names nothing and its top module is one of the
  project's own packages, it falls back to its last name, but only to a symbol inside the module it
  is imported from: `from pkg import Name` finds a re-exported `pkg.sub.Name`, never a `Name`
  elsewhere in the project, and `from typing import get_origin` never finds the project's own
  `get_origin` just because the project also has a `typing` module.
- A link with a line fragment (`billing.py#L40`) mentions the innermost symbol on that line. A range
  (`#L40-L52`) mentions the innermost symbol holding all of it, or the file when no one symbol does.

### Which links are on by default

Two kinds of mention point at the wrong symbol too often to link by default:

- **a bare name** (`Backup` in a doc about a Kubernetes resource the project also models as a type);
- **a name several symbols share**.

Their names keep the placeholder with `reason: kind_off` and the number of matching symbols in
`candidates`, so nothing is lost: `AURYN_DOC_LINKS=all` links them as the table above says. The rest
link when they match one symbol: paths and links to code files, qualified names, a variable's member,
imports, and doc-comment links.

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

A project often ships the same docs more than once: translations (`docs/zh-CN/`, `README.ja.md`) and
old versions (`versioned_docs/version-1.2/`, `docs/v0.21/`). Their code names are the main docs'
names again, so they only repeat links, and in a language the agent does not search in. A language
or version folder is left out when most of its pages have a twin in the main docs; a translated
README is left out next to the README. A folder whose pages exist nowhere else (the only docs a
project has, or `api/v1/` and `api/v2/` describing two live APIs) stays. `AURYN_DOC_COPIES=keep`
reads every copy.

### Sync with git

- A commit re-reads only the docs it changed, plus the docs that link into them (a target heading may
  have appeared or gone). The same change detection as code (ADR 0002): commit diffs and working-tree
  saves. A change to an `.rst` file, or to a doc an `.rst` file links to or includes, rebuilds all
  docs (a `:ref:` label can point into any file), and so does a change that turns a doc into a copy
  or back.
- The stitch computes its layer in memory and writes only the edges and placeholders whose
  fingerprint changed. A sync with no relevant change writes nothing.
- Docs first or code first ends in the same graph: a name waits as a placeholder until the code has
  it.
- A test walks commits forward, back and repeated, and checks the synced graph equals a full rebuild.

## Doc comments: the links inside them

Every language ingestor already stores a symbol's doc comment as `doc`. Doc comments also link to
code, in each language's own syntax: `{@link Foo#bar(int)}` (Java), `[Foo::bar]` (Rust), `[Foo.bar]`
(Kotlin), `[pkg.Name]` (Go), ` ``Foo/bar`` ` (Swift), `<see cref="Foo.Bar"/>` (C#), `{@link Foo}`
(TypeScript), `` [`f`](@ref) `` (Julia), `:meth:` roles and `[x][pkg.X]` (Python). These links are the
writer's own "see also": exact, and checked by the language's doc tool.

### How real doc tools resolve them

Compiler-backed tools resolve a doc link with the compiler's own scope: rustdoc (the item's module,
`use` imports, `Self`, `crate::`), javadoc (the class, enclosing classes, supertypes, the package,
imports), Dokka ("as if the name was used inside the element"), Roslyn (`using` directives), TypeScript
since 4.3. Doc-site tools (DocC, Sphinx, mkdocstrings) start at the current context and widen outward.
A link that resolves to nothing stays a warning, not a guess (rustdoc `broken_intra_doc_links`, C#'s
`!:` id).

Code indexes: Kythe stores a `doc` node, a `documents` edge to the symbol and a `ref/doc` edge to each
link target. SCIP and LSIF have no model for links in docs. rust-analyzer resolves doc links for
go-to-definition but keeps them out of find-references.

### Decision

1. **Read in the ingestor, with the standard parser.** Each ingestor stores `doc_links` next to `doc`:
   the targets its language's standard doc parser finds (`core.doclinks`: tree-sitter-javadoc,
   tree-sitter-jsdoc, an XML parser for C#, pulldown-cmark for the Markdown-based syntaxes, docutils for
   Sphinx roles). Being a node property, it is incremental for free: the delta sync rewrites it with
   the node. A Java or C# link keeps its parameter types, which pick one overload.
2. **Resolve in one shared pass, by scope.** The docs stitch resolves every `doc_links` target the way
   the doc tools do, from the documented symbol outward. Its scope is its place in the containment its
   id spells: candidates sharing the longest id path with it win (its own members, then its class, its
   package or module, its project), and at equal depth the one in its own file, then its folder (a Go
   package comment is stored on its File; the package is the folder). `#bar` and `Self::bar` are
   members of its own type, else of a type enclosing it, else of a supertype (`EXTENDS`, `IMPLEMENTS`,
   `EMBEDS`, nearest first) -- javadoc's order; `Foo#bar` reaches an inherited `bar` the same way.
   `a.b.C` must match a container chain or, for a module that is not a node (a Go package dir), the
   folders of the candidate's file. A type wins over its same-named constructor. Names match in their
   exact case.
3. **One edge, kept out of call queries.** A resolved link is `MENTIONS {via: doc_link, resolution,
   text}` from the documented symbol to the target: `member`, `scope` or `qualified` when one symbol
   matches, `several` (with `candidates`) when 2–20 tie. A link that matches nothing becomes the same
   `CodeRef` placeholder the doc files use, so it connects by itself when the code appears. `who_calls`
   and `impact` never follow MENTIONS.

**Imports.** An ingestor that keeps a file's imports stores them on its File node as `imports`, one
`"<local name>=<path as written>"` each (`TypeToken=com.google.gson.reflect.TypeToken`,
`json=encoding/json`, `*=java.util` for a package imported whole); Java and Go do. A link whose first
name is imported is tried as the imported path, the full path first, then shorter down to two parts --
never as the bare name: with `import java.util.List`, `{@link List}` is the JDK's (a placeholder named
`java.util.List`), not a project class that is also called `List`. A package imported whole breaks a
tie the scope rule leaves. As in rustdoc, `x!` names a macro and `x()` a function, never a same-named
module. A link from an ingestor that stores no imports (Rust, Kotlin, C#, TypeScript, Swift, Python,
Julia) resolves by scope alone.

## What the agent gets

No new tool. With main's tool set:

| The agent has | It calls | It gets back |
|---|---|---|
| a name | `locate` | the code, and doc sections whose heading matches |
| a symbol | `get_context` | its doc, plus `docs`: what its doc links to and the sections and doc comments that name it, each with file and line, surest first (10 each) |
| a symbol | `related` (in) | the doc sections that mention it (heading, file, line) |
| a doc section | `related` (out) | the code it names, its sub-sections, the docs it links to |
| ids | `get_entities` | the section text |
| a question in its own words | `ask` (`AURYN_MCP_TOOLS=explore`) | the code that answers it, the explaining comment inside that code when the question's words match one, and the doc sections that share the question's words or name that code, quoted with file and line |

MENTIONS leave `get_context`'s generic neighbour list: they are served in its `docs` block.

## Consequences

- New dependencies, each a standard parser: pyromark (`auryn-core` and `auryn-markdown`), docutils
  (`auryn-markdown` and `auryn-python`), tree-sitter-javadoc (`auryn-java`) and tree-sitter-jsdoc
  (`auryn-typescript`).
- The stitch reads the whole docs layer on every run (it writes only what changed). Reconciling by
  name, only for the names a commit touched, is the next step if it shows in sync times.
- A doc that still names a renamed symbol keeps a `not_found` placeholder: stale docs become
  visible.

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
| Trained tagger (ARCLIN-style) | Needs labelled data per project |
| Hand-written Markdown and reST readers | They miss what renderers accept (nested lists, MkDocs blocks, Sphinx roles); the standard parsers read what the writer sees |

## References

- B. Dagenais, M. Robillard, *Recovering traceability links between an API and its learning resources*, ICSE 2012 (RecoDoc). <https://www.cs.mcgill.ca/~martin/papers/icse2012b.pdf>
- P. Rigby, M. Robillard, *Discovering essential code elements in informal documentation*, ICSE 2013.
- A. Bacchelli, M. Lanza, R. Robbes, *Linking e-mails and source code artifacts*, ICSE 2010.
- Doxygen, *Automatic link generation*. <https://doxygen.nl/manual/autolink.html>
- Linux kernel, `Documentation/sphinx/automarkup.py`.
- Y. Huo et al., *ARCLIN: Automated API Mention Resolution for Unformatted Texts*, ICSE 2022. <https://arxiv.org/abs/2201.01459>
- rustdoc, *Linking to items by name*. <https://doc.rust-lang.org/rustdoc/write-documentation/linking-to-items-by-name.html>
- *Documentation Comment Specification for the Standard Doclet* (javadoc). <https://docs.oracle.com/en/java/javase/21/docs/specs/javadoc/doc-comment-spec.html>
- Kotlin, *Document Kotlin code: KDoc*. <https://kotlinlang.org/docs/kotlin-doc.html>
- Go, *Go Doc Comments*. <https://go.dev/doc/comment>
- C#, *Recommended XML tags for documentation comments*. <https://learn.microsoft.com/en-us/dotnet/csharp/language-reference/xmldoc/recommended-tags>
- Kythe, *Schema* (`doc`, `documents`, `ref/doc`). <https://kythe.io/docs/schema/>
- rust-analyzer, find-all-references in comments. <https://rust-lang.github.io/rust-analyzer/src/ide/references.rs.html>
