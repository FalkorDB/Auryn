# auryn-tcl

Tcl language plugin for [Auryn](https://github.com/FalkorDB/Auryn). It reads `.tcl` files with a
small built-in reader (no grammar dependency) and writes a flat graph:

- `File -[HAS_FUNCTION]-> Function` for every `proc` (named `ns::name` inside `namespace eval ns`);
- `CALLS` from a proc, and from a file's own top-level code, to the procs and commands it invokes;
- `File -[IMPORTS]-> File` for every static `source` path.

Calls from top-level code come from the File node because Tcl test suites run their tests at the
top level of a test file: a change to a helper proc then reaches the test files that run it.
