"""What the fast scanner reads off one `.lean` file (scanner.py), before resolution binds names."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RawRef:
    name: str  # an identifier as written in the body (`foo`, `List.map`, `Tree.insert_ok`)
    line: int  # 1-based


@dataclass
class RawDecl:
    name: str  # the full name: the enclosing namespaces + the written name (`_root_.` honoured)
    kind: str  # theorem | def | instance | opaque | axiom | structure | class | inductive
    private: bool
    line_start: int  # the first line of its doc comment, attributes or keyword -- as Lean ranges it
    line_end: int
    namespace: str  # the namespace the declaration is written in
    opens: list[str]  # the `open`ed namespaces in effect
    doc: str = ""
    source: str = ""
    refs: list[RawRef] = field(default_factory=list)
    members: list[str] = field(default_factory=list)  # constructor / field names of a type


@dataclass
class RawFile:
    path: str
    module: str = ""  # the Lean module the file is (`FalkorCore.Value`); set by whoever knows the Lake roots
    root: str = ""  # the Lake project (directory) holding the file; set alongside `module`
    imports: list[str] = field(default_factory=list)  # module names (`FalkorCore.Value`)
    decls: list[RawDecl] = field(default_factory=list)
    text_lines: list[str] = field(default_factory=list)  # the file's lines, for declarations only Lean saw
