"""The Auryn rule block `auryn install` puts in the user's Claude Code CLAUDE.md.

Claude Code loads CLAUDE.md as instructions the agent follows, where a SessionStart note or a hook
message reads as a hint. In benchmark runs the hint alone got the auryn tools loaded and then
skipped for grep; graphify, whose rule sits in CLAUDE.md and points at one-step shell commands, was
used in every run. So the rule points at the shell commands (`auryn def/callers/callees/path`),
which an agent runs from Bash like grep -- no tool loading, one step.

The block is fenced by markers, so a re-install refreshes it in place and uninstall takes out
exactly what we wrote; everything else in the file is left byte-for-byte as it was. It names the
SessionStart note as its trigger, so outside an indexed folder it asks for nothing (and the
commands themselves exit with a clear message there).
"""

from __future__ import annotations

from pathlib import Path

BEGIN = "<!-- auryn:begin -->"
END = "<!-- auryn:end -->"

RULE = f"""{BEGIN}
## Auryn code graph

When a session starts with an `[auryn] ... has an Auryn code graph` note, the folder is indexed.
For a structural question -- where X is defined, who calls X, what X calls, how A reaches B, what
breaks if X changes -- run these from Bash before you grep or read source files:

- `auryn def NAME` -- where it is defined (file:line, signature)
- `auryn callers NAME` -- each caller under its file, with the call line and its code, across every
  repo in the graph; `--depth 3` for callers of callers (blast radius)
- `auryn callees NAME` -- what it calls, with the call lines
- `auryn path FROM TO` -- the call chain between two symbols

A name shared by several symbols gets an answer for the most-called ones; pass `Class.method` for
just one. If `auryn` says it can't reach the graph database (a sandboxed shell), use the
`mcp__auryn__*` tools for the same questions instead of grepping. Read only the lines they point
to; don't grep again to confirm what they show. Put this rule in every subagent prompt that
explores code.
{END}
"""


def _strip(text: str) -> str:
    """`text` without our block (and the blank line we added before it). A begin marker whose end
    marker is gone bounds nothing, so the user's lines after it are kept."""
    start = text.find(BEGIN)
    if start < 0:
        return text
    end = text.find(END, start)
    if end < 0:
        return text
    end += len(END)
    if text[end:end + 1] == "\n":
        end += 1
    head = text[:start]
    if head.endswith("\n\n"):
        head = head[:-1]
    return head + text[end:]


def install(path: Path) -> None:
    """Add (or refresh) the block at the end of `path`, creating the file if needed."""
    path = Path(path)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    base = _strip(text)
    sep = "" if not base else ("\n" if base.endswith("\n") else "\n\n")  # one blank line before
    new = base + sep + RULE
    if new != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new, encoding="utf-8")


def uninstall(path: Path) -> None:
    """Take our block out of `path`; delete the file if it held nothing else."""
    path = Path(path)
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    base = _strip(text)
    if base == text:
        return
    if base.strip():
        path.write_text(base, encoding="utf-8")
    else:
        path.unlink()


def is_installed(path: Path) -> bool:
    path = Path(path)
    return path.exists() and BEGIN in path.read_text(encoding="utf-8")
