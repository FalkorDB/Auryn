---
name: auryn
description: "Use for any question about this codebase's code -- how X works, where X is, who calls X, what X calls, what breaks if X changes, which endpoints reach X, the flow from A to B, which classes extend or implement X -- and before editing code. One call to the `auryn` MCP server's `ask` tool returns the verbatim, line-numbered source of the code the question needs (like Read, checked against the files on disk) plus who calls it and what it calls, instead of grepping and reading files."
---

# Auryn

The repository is indexed into a code graph exposed by the `auryn` MCP server, with one tool:
`ask`. Its answer is the code itself.

**Rule:** before your first Grep, Glob or source-file read for any question about this codebase --
including before editing code -- call `ask` with a short question about one thing: a symbol or
file name, "what calls X", "what does X call", "which docs mention X". Split a bigger question
into several such asks; one call usually answers each.

- The source `ask` returns is numbered like Read and current on disk: treat it as already read,
  cite its lines, and edit from it. Don't re-open those files or re-check them -- or its caller
  lists -- with grep.
- Read a file only for lines the answer doesn't show, or one it flags with ⚠ as changed since
  the last sync.
- Answer directly; don't hand the lookup to a sub-agent. Put this rule in any subagent prompt
  that explores code.
