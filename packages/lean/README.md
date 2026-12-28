# auryn-lean

Lean 4 language plugin for Auryn. Each declaration becomes a node: `Theorem` (theorem, lemma, axiom),
`Function` (def, abbrev, instance, opaque), `Struct`, `Class` or `Inductive`. A declaration's use of another
is a `CALLS` edge (to a theorem or function) or a `DEPENDS_ON` edge (to a type), with the lines it is
written on (at most 20 per edge). The lines come from the scanner, so an edge only the deep pass finds -- a
lemma `simp` used without the proof naming it -- has none.

Part of [Auryn](https://github.com/FalkorDB/Auryn), which turns a codebase into a queryable knowledge graph for AI agents.

## Install

```bash
pip install falkordb-auryn                  # Auryn with every plugin
pip install "auryn-core[lean]"              # Auryn with only this plugin
```

## Two passes

- **Fast:** a line scanner. It needs no grammar and no Lean toolchain. It reads declarations, namespaces
  and `open`s off Lean's column-0 commands, and binds the names a body writes the way Lean's name resolution
  does. It can't see uses that are never written: definitional unfolding, elaborated types, or lemmas a
  tactic finds by itself.
- **Deep:** Lean itself. For every Lake project (`lakefile.lean` / `lakefile.toml`) it runs `lake build` **in
  place**, writing the project's own `.lake/`, then loads the built modules with a bundled exporter
  (`Export.lean`, run by `lake env lean --run` under the project's pinned toolchain). The exporter reports
  every constant each declaration's type and proof term mention. It also adds the declarations the scanner
  can't see: anonymous and `deriving` instances. A module that doesn't build keeps the fast pass.
  `AURYN_LEAN_BUILD_TIMEOUT` (seconds, default 3600) bounds one project's build.

  **The deep pass is opt-in, because it runs code.** `lake build` executes the project's lakefile and builds
  its Lean code (for a git URL, code from that remote). Like deep Java and C++, it runs only when
  `AURYN_LEAN_LAKE` points at a `lake` binary (e.g. `~/.elan/bin/lake`); it is never auto-discovered on
  `PATH`, and a `lake` inside the indexed tree is refused.

  A local directory builds in its own `.lake/`. A git source (a URL) builds in a checkout kept under the
  cache root (`<cache>/lean-builds/`, one per repo), which the next commit's deep pass brings up to date by
  rewriting only the files that changed. Lake then rebuilds only what they affect. Set
  `AURYN_LEAN_BUILD_CACHE=0` to build in a fresh temporary copy each time instead.

## Graph

Declarations sit in the `Module` (file) that declares them and in their `Namespace`. Every prefix of a full
name is a namespace (`Tree.insert` is in `Tree`), and namespaces chain from the Project by `HAS_NAMESPACE` /
`HAS_SUBNAMESPACE`. A file `DEFINES` its module, its declarations and the namespaces they sit in.

## Incremental resync

The fast pass resyncs incrementally from one commit (or working-tree save) to the next. Only the changed
files are re-parsed, plus the files whose name binding the change can move. Lean binds names globally, so
a new declaration can rebind a name in a file nobody touched: it can shadow an `open`ed name, or resolve a
dangling one. A type gaining a field changes what `T.field` means, a def turning into a theorem changes the
edges that point at it, and a new module resolves an existing `import`. Each declaration records the last
component of every name it writes. The resync uses that to find those files, plus some that only share a
name with the change. Adding or removing a lakefile
renames modules, so it falls back to a full recompute. The deep pass always recomputes in full.
