"""Delta-sync oracle for Java's typed call receivers (locals, parameters, fields, static types).

A receiver typed from a declaration binds a CALLS edge to a project method -- its own type's or an
inherited one -- or, while the type isn't in the project, to an `extern://java/<fqcn>#<m>` placeholder,
or to nothing (a project type that lacks the member). Every hop below changes what such a receiver
resolves to WITHOUT touching the calling file (the type is added, gains/loses the member, is
re-parented, a same-named type takes precedence, the type is deleted), so incremental == full only
holds if the delta re-resolves the untouched caller. walk_and_assert checks node-for-node /
edge-for-edge equality with a fresh full ingest at every hop, forward and backward."""

from __future__ import annotations

from ._helpers import GitRepo, lang_report, walk_and_assert

_USE = (
    "package app;\n\nimport com.lib.Client;\nimport other.*;\n\npublic class Use {\n"
    "    private Holder holder;\n"
    "    public void run(Client client, Child child) {\n"
    "        Store s = new Store();\n"       # same-package type, no import: bare name until it exists
    "        s.put(1);\n"
    "        var c = new Cache();\n"
    "        c.put(2);\n"
    "        client.send();\n"               # imported: extern://java/com.lib.Client#send until it exists
    "        holder.hold();\n"               # a field receiver
    "        Registry.lookup();\n"           # a static call on a type name
    "        child.save();\n"                # inherited from Child's superclass
    "        Box b = null;\n"
    "        b.fill();\n"                    # Box exists without fill: no edge until it gains one
    "        Gadget g = null;\n"
    "        g.spin();\n"                    # other.Gadget (wildcard import) until app.Gadget exists
    "    }\n}\n"
)


def _cls(pkg: str, name: str, *methods: str, extends: str = "") -> str:
    ext = f" extends {extends}" if extends else ""
    body = "".join(f"    public void {m}() {{}}\n" for m in methods)
    return f"package {pkg};\n\npublic class {name}{ext} {{\n{body}}}\n"


_MAKE = (  # only a `new` of an imported type: extern://java/com.lib.Client#Client until Client exists
    "package app;\n\nimport com.lib.Client;\n\npublic class Make {\n"
    "    public void make() {\n        new Client();\n    }\n}\n"
)
_STORE = "package app;\n\npublic class Store {\n    public Store() {}\n    public void put(int v) {}\n}\n"
_STORE_NO_PUT = "package app;\n\npublic class Store {\n    public Store() {}\n    public void other() {}\n}\n"
_CACHE = "package app;\n\npublic class Cache {\n    public Cache() {}\n    public void put(int v) {}\n}\n"


def _build(repo: GitRepo) -> list[str]:
    shas = []
    repo.write({
        "app/Use.java": _USE, "app/Make.java": _MAKE, "app/Cache.java": _CACHE, "app/Holder.java": _cls("app", "Holder", "other"),
        "app/Box.java": _cls("app", "Box", "empty"), "app/Base.java": _cls("app", "Base", "save"),
        "app/Base2.java": _cls("app", "Base2", "save"), "app/Child.java": _cls("app", "Child", extends="Base"),
        "other/Gadget.java": _cls("other", "Gadget", "spin"),
    })
    shas.append(repo.commit("c1 Store/Client/Registry missing; Box, Holder lack the member; child.save -> Base.save"))
    repo.write({"app/Store.java": _STORE})
    shas.append(repo.commit("c2 add Store: untouched caller's s.put now resolves to Store.put"))
    repo.write({"app/Store.java": _STORE_NO_PUT})
    shas.append(repo.commit("c3 Store loses put: the edge is dropped (project type, missing member)"))
    repo.write({"com/lib/Client.java": _cls("com.lib", "Client", "close")})
    shas.append(repo.commit("c4 add com.lib.Client without send or a constructor: both imported placeholders are dropped"))
    repo.write({"com/lib/Client.java": _cls("com.lib", "Client", "send"), "app/Box.java": _cls("app", "Box", "fill"),
                "app/Holder.java": _cls("app", "Holder", "hold")})
    shas.append(repo.commit("c5 Client, Box, Holder gain the member: the dropped calls bind"))
    repo.write({"app/Gadget.java": _cls("app", "Gadget", "spin"), "app/Registry.java": _cls("app", "Registry", "lookup")})
    shas.append(repo.commit("c6 add app.Gadget (takes precedence over other.Gadget) and app.Registry"))
    repo.write({"app/Child.java": _cls("app", "Child", "save", extends="Base")})
    shas.append(repo.commit("c7 Child overrides save: child.save retargets from Base.save"))
    repo.write({"app/Child.java": _cls("app", "Child", extends="Base2")})
    shas.append(repo.commit("c8 Child drops the override and extends Base2: child.save -> Base2.save"))
    repo.rm("app/Store.java", "app/Cache.java", "app/Gadget.java", "app/Registry.java")
    shas.append(repo.commit("c9 delete Store, Cache, app.Gadget, Registry: placeholders / other.Gadget again"))
    return shas


def _assert_incremental(reports, label: str) -> None:
    """Each hop after the cold first ingest took the delta path (it reused cached files), so the
    equality above certifies the incremental resolve, not a full rebuild."""
    for i, report in enumerate(reports[1:], 1):
        result = lang_report(report, "java").result
        assert result is not None and result.files_cached > 0, f"{label} hop {i}: no cached file -- not a delta"


def test_java_typed_receivers_track_incremental(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas, project="jrecv",
                              label="java recv fwd")
    _assert_incremental(reports, "java recv fwd")
    idx = [0, 4, 1, 3, 0, 2, 4, 1, 8, 5, 7, 6, 2, 8, 0, 6, 4]
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [shas[i] for i in idx],
                              project="jrecv", label="java recv leap")
    _assert_incremental(reports, "java recv leap")
