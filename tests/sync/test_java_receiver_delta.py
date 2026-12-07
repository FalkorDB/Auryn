"""Delta-sync oracle for Java's typed call receivers (locals, parameters, fields, static types).

A receiver typed from a declaration binds a CALLS edge to a project method -- its own type's or an
inherited one -- or, while the type isn't in the project, to an `extern://java/<fqcn>#<m>` placeholder,
or to nothing (a project type that lacks the member). Every hop below changes what such a receiver
resolves to WITHOUT touching the calling file (the type is added, gains/loses the member or an
overload, is re-parented, a same-named type takes precedence, the type is deleted), so incremental ==
full only holds if the delta re-resolves the untouched caller. walk_and_assert checks node-for-node /
edge-for-edge equality with a fresh full ingest at every hop, forward and backward.

Equality alone passes if both engines get a call wrong the same way, so `test_java_typed_receivers_bind
_as_claimed` pins what each call binds to in a full ingest at every commit."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo, lang_report, walk_and_assert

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
    "        URLS.open();\n"                 # CONSTANT_CASE: no edge until a project type URLS exists
    "        child.save();\n"                # inherited from Child's superclass
    "        Box b = null;\n"
    "        b.fill(\"x\");\n"               # Box exists without fill: no edge until it gains one
    "        Gadget g = null;\n"
    "        g.spin();\n"                    # other.Gadget (wildcard import) until app.Gadget exists
    "        Outer.Inner oi = null;\n"
    "        oi.deep();\n"                   # extern://java/Outer.Inner#deep until app.Outer exists
    "    }\n}\n"
)
_MAKE = (  # only a `new` of an imported type: extern://java/com.lib.Client#Client until Client exists
    "package app;\n\nimport com.lib.Client;\n\npublic class Make {\n"
    "    public void make() {\n        new Client();\n    }\n}\n"
)
# A root-level file in the default package: its method ids sit at `java://<proj>.class...`, outside the
# project's `java://<proj>/` id range.
_ROOT = "import app.Box;\n\npublic class Root {\n    public void r(Box b) {\n        b.fill(\"r\");\n    }\n}\n"


def _cls(pkg: str, name: str, *methods: str, extends: str = "", body: str = "") -> str:
    ext = f" extends {extends}" if extends else ""
    members = "".join(f"    public void {m}() {{}}\n" for m in methods)
    return f"package {pkg};\n\npublic class {name}{ext} {{\n{members}{body}}}\n"


_STORE = "package app;\n\npublic class Store {\n    public Store() {}\n    public void put(int v) {}\n}\n"
_STORE_NO_PUT = "package app;\n\npublic class Store {\n    public Store() {}\n    public void other() {}\n}\n"
_CACHE = "package app;\n\npublic class Cache {\n    public Cache() {}\n    public void put(int v) {}\n}\n"
_FILL_STR = "    public void fill(String s) {}\n"
_FILL_INT = "    public void fill(int n) {}\n"  # its id `fill(int)` sorts before `fill(string)`: full picks it
_OUTER = "package app;\n\npublic class Outer {\n    public static class Inner {\n        public void deep() {}\n    }\n}\n"


def _build(repo: GitRepo) -> list[str]:
    shas = []
    repo.write({
        "app/Use.java": _USE, "app/Make.java": _MAKE, "Root.java": _ROOT, "app/Cache.java": _CACHE,
        "app/Holder.java": _cls("app", "Holder", "other"), "app/Box.java": _cls("app", "Box", "empty"),
        "app/Base.java": _cls("app", "Base", "save"), "app/Base2.java": _cls("app", "Base2", "save"),
        "app/Child.java": _cls("app", "Child", extends="Base"), "other/Gadget.java": _cls("other", "Gadget", "spin"),
    })
    shas.append(repo.commit("c1 Store/Client/Registry/URLS/Outer missing; Box, Holder lack the member"))
    repo.write({"app/Store.java": _STORE})
    shas.append(repo.commit("c2 add Store: untouched caller's s.put now resolves to Store.put"))
    repo.write({"app/Store.java": _STORE_NO_PUT})
    shas.append(repo.commit("c3 Store loses put: the edge is dropped (project type, missing member)"))
    repo.write({"com/lib/Client.java": _cls("com.lib", "Client", "close")})
    shas.append(repo.commit("c4 add com.lib.Client without send or a constructor: both imported placeholders are dropped"))
    repo.write({"com/lib/Client.java": _cls("com.lib", "Client", "send"),
                "app/Box.java": _cls("app", "Box", body=_FILL_STR), "app/Holder.java": _cls("app", "Holder", "hold")})
    shas.append(repo.commit("c5 Client, Box, Holder gain the member: the dropped calls bind"))
    repo.write({"app/Gadget.java": _cls("app", "Gadget", "spin"), "app/Registry.java": _cls("app", "Registry", "lookup")})
    shas.append(repo.commit("c6 add app.Gadget (takes precedence over other.Gadget) and Registry"))
    repo.write({"app/Child.java": _cls("app", "Child", "save", extends="Base")})
    shas.append(repo.commit("c7 Child overrides save: child.save retargets from Base.save"))
    repo.write({"app/Child.java": _cls("app", "Child", extends="Base2")})
    shas.append(repo.commit("c8 Child drops the override and extends Base2: child.save -> Base2.save"))
    repo.rm("app/Store.java", "app/Cache.java", "app/Gadget.java", "app/Registry.java")
    shas.append(repo.commit("c9 delete Store, Cache, app.Gadget, Registry: placeholders / other.Gadget again"))
    repo.write({"app/Box.java": _cls("app", "Box", body=_FILL_INT + _FILL_STR)})
    shas.append(repo.commit("c10 Box gains a fill overload whose id sorts first: b.fill retargets to it"))
    repo.write({"other/URLS.java": _cls("other", "URLS", "open")})
    shas.append(repo.commit("c11 add other.URLS: the CONSTANT_CASE receiver now names a project type"))
    repo.write({"app/Outer.java": _OUTER})
    shas.append(repo.commit("c12 add app.Outer with nested Inner: oi.deep leaves its placeholder"))
    return shas


def _p(tail: str) -> str:
    return f"java://jrecv/package/{tail}"


_X = "extern://java/"
# What each claimed call binds to in a FULL ingest, per commit (index into _build's shas).
_BASE = {
    "new Store": _X + "Store#Store", "s.put": _X + "Store#put",
    "new Cache": _p("app.class.cache.method.cache()"), "c.put": _p("app.class.cache.method.put(int)"),
    "client.send": _X + "com.lib.Client#send", "holder.hold": None, "Registry.lookup": _X + "Registry#lookup",
    "URLS.open": None, "child.save": _p("app.class.base.method.save()"), "b.fill": None,
    "g.spin": _p("other.class.gadget.method.spin()"), "oi.deep": _X + "Outer.Inner#deep",
}
_STEPS = [
    {},
    {"new Store": _p("app.class.store.method.store()"), "s.put": _p("app.class.store.method.put(int)")},
    {"s.put": None},
    {"client.send": None},
    {"client.send": _p("com.lib.class.client.method.send()"), "holder.hold": _p("app.class.holder.method.hold()"),
     "b.fill": _p("app.class.box.method.fill(string)")},
    {"g.spin": _p("app.class.gadget.method.spin()"), "Registry.lookup": _p("app.class.registry.method.lookup()")},
    {"child.save": _p("app.class.child.method.save()")},
    {"child.save": _p("app.class.base2.method.save()")},
    {"new Store": _X + "Store#Store", "s.put": _X + "Store#put", "new Cache": _X + "Cache#Cache",
     "c.put": _X + "Cache#put", "g.spin": _p("other.class.gadget.method.spin()"), "Registry.lookup": _X + "Registry#lookup"},
    {"b.fill": _p("app.class.box.method.fill(int)")},
    {"URLS.open": _p("other.class.urls.method.open()")},
    {"oi.deep": _p("app.class.outer.class.inner.method.deep()")},
]


def _claims() -> list[set[str]]:
    out, cur = [], dict(_BASE)
    for step in _STEPS:
        cur.update(step)
        out.append({t for t in cur.values() if t is not None})
    return out


def _assert_incremental(reports, label: str) -> None:
    """Each hop after the cold first ingest took the delta path (it reused cached files), so the
    equality above certifies the incremental resolve, not a full rebuild."""
    for i, report in enumerate(reports[1:], 1):
        result = lang_report(report, "java").result
        assert result is not None and result.files_cached > 0, f"{label} hop {i}: no cached file -- not a delta"


def test_java_typed_receivers_bind_as_claimed(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    run_id = _p("app.class.use.method.run(client,child)")
    for i, (sha, claim) in enumerate(zip(shas, _claims())):
        g = fresh_graph(falkordb_connection, "jclaim")
        try:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "jrecv")
            got = {str(t) for (t,) in g.ro_query(
                "MATCH (m {id: $id})-[:CALLS]->(t) RETURN t.id", {"id": run_id}).result_set}
            root = {str(t) for (t,) in g.ro_query(
                "MATCH (m {id: $id})-[:CALLS]->(t) RETURN t.id", {"id": "java://jrecv.class.root.method.r(box)"}).result_set}
        finally:
            drop(g)
        assert got == claim, f"c{i + 1}: missing {claim - got}, unexpected {got - claim}"
        assert root == {t for t in claim if "box.method.fill" in t}, f"c{i + 1} Root.r: {root}"  # same as b.fill


def test_java_typed_receivers_track_incremental(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas, project="jrecv",
                              label="java recv fwd")
    _assert_incremental(reports, "java recv fwd")
    idx = [0, 4, 1, 3, 0, 2, 4, 1, 8, 5, 7, 6, 2, 8, 0, 6, 4, 9, 4, 9, 10, 9, 11, 10, 0]
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [shas[i] for i in idx],
                              project="jrecv", label="java recv leap")
    _assert_incremental(reports, "java recv leap")


def test_duplicate_type_winner_matches_full(tmp_path, falkordb_connection):
    """Two files define one type id (`src/main` and `src/test` copies of `app.Box`). The definition a full
    resolve keeps (first by path) decides the call; the delta must judge the edit by that same one."""
    repo = GitRepo.init(tmp_path / "repo")
    main, test = "src/main/java/app/Box.java", "src/test/java/app/Box.java"
    use = "package app;\n\npublic class Use {\n    void run() {\n        Box b = null;\n        b.fill();\n    }\n}\n"
    repo.write({"src/main/java/app/Use.java": use, main: _cls("app", "Box", "empty")})
    shas = [repo.commit("c1 Box without fill")]
    repo.write({main: _cls("app", "Box", "fill"), test: _cls("app", "Box", "other")})
    shas.append(repo.commit("c2 main Box gains fill; a test Box (sorts after) lacks it"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]], project="jdup",
                    label="java dup winner")


def test_case_only_type_rename_re_resolves_callers(tmp_path, falkordb_connection):
    """`app.Foo` -> `app.FOO` keeps the lowercased type and method ids, yet `Foo f` in the same package now
    names `other.Foo` (wildcard import): the caller must re-resolve."""
    repo = GitRepo.init(tmp_path / "repo")
    use = ("package app;\n\nimport other.*;\n\npublic class Use {\n    void run() {\n        Foo f = null;\n"
           "        f.save();\n    }\n}\n")
    foo = "package app;\n\nclass {name} {{\n    public void save() {{}}\n}}\n"
    repo.write({"app/Use.java": use, "app/Foo.java": foo.format(name="Foo"), "other/Foo.java": _cls("other", "Foo", "save")})
    shas = [repo.commit("c1 Foo f -> app.Foo.save")]
    repo.write({"app/Foo.java": foo.format(name="FOO")})
    shas.append(repo.commit("c2 app.Foo renamed FOO: Foo f -> other.Foo.save"))
    walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0]], project="jcase",
                    label="java case rename")
