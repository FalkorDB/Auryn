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
        "        child.hide();\n"  # Base.hide is private: not inherited -> no edge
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
_NEST = ("package app;\n\npublic class Nest {\n    void a(Outer.Inner x) {\n        x.deep();\n"
         "        new Outer.Inner();\n    }\n}\n")
_IMP = "package q;\n\nimport app.Outer.Inner;\n\npublic class Imp {\n    void b(Inner y) {\n        y.deep();\n    }\n}\n"
_OUTER = "package app;\n\npublic class Outer {\n    public static class Inner {\n        public void deep() {}\n    }\n}\n"


def _build(repo: GitRepo) -> list[str]:
    shas = []
    repo.write({
        "app/Use.java": _USE, "app/Make.java": _MAKE, "Root.java": _ROOT, "app/Cache.java": _CACHE,
        "app/Holder.java": _cls("app", "Holder", "other"), "app/Box.java": _cls("app", "Box", "empty"),
        "app/Base.java": _cls("app", "Base", "save", body="    private void hide() {}\n"), "app/Base2.java": _cls("app", "Base2", "save"),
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
    repo.write({"app/Nest.java": _NEST, "q/Imp.java": _IMP})
    shas.append(repo.commit("c13 new callers of the CACHED nested app.Outer.Inner (seeded, not re-parsed)"))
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
    {},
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


def _targets(g, method_id: str) -> set[str]:
    return {str(t) for (t,) in g.ro_query("MATCH (m {id: $id})-[:CALLS]->(t) RETURN t.id", {"id": method_id}).result_set}


def test_java_typed_receivers_bind_as_claimed(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    nested = _p("app.class.outer.class.inner.method.deep()")
    for i, (sha, claim) in enumerate(zip(shas, _claims())):
        g = fresh_graph(falkordb_connection, "jclaim")
        try:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "jrecv")
            got = _targets(g, _p("app.class.use.method.run(client,child)"))
            root = _targets(g, "java://jrecv.class.root.method.r(box)")
            make = _targets(g, _p("app.class.make.method.make()"))
            nest, imp = _targets(g, _p("app.class.nest.method.a(outer.inner)")), _targets(g, _p("q.class.imp.method.b(inner)"))
        finally:
            drop(g)
        assert got == claim, f"c{i + 1}: missing {claim - got}, unexpected {got - claim}"
        assert root == {t for t in claim if "box.method.fill" in t}, f"c{i + 1} Root.r: {root}"  # same as b.fill
        # `new Client()` of the imported type: its placeholder until Client exists (c4), which has no constructor
        assert make == ({_X + "com.lib.Client#Client"} if i < 3 else set()), f"c{i + 1} Make.make: {make}"
        if i == 12:  # the nested type's file is cached when these callers arrive; `new Outer.Inner()` has no ctor
            assert nest == {nested} and imp == {nested}, (nest, imp)


def test_java_typed_receivers_track_incremental(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = _build(repo)
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas, project="jrecv",
                              label="java recv fwd")
    _assert_incremental(reports, "java recv fwd")
    idx = [0, 4, 1, 3, 0, 2, 4, 1, 8, 5, 7, 6, 2, 8, 0, 6, 4, 9, 4, 9, 10, 9, 11, 10, 11, 12, 0]
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", [shas[i] for i in idx],
                              project="jrecv", label="java recv leap")
    _assert_incremental(reports, "java recv leap")


def test_duplicate_type_winner_matches_full(tmp_path, falkordb_connection):
    """Two files define one type id (`src/main` and `src/test` copies of `app.Box`). The definition a full
    resolve keeps (first by path) decides the call; the delta must judge the edit by that same one."""
    repo = GitRepo.init(tmp_path / "repo")
    main, test = "src/main/java/app/Box.java", "src/test/java/app/Box.java"
    use = "package app;\n\npublic class Use {\n    void run() {\n        Box b = null;\n        b.fill();\n    }\n}\n"
    repo.write({"src/main/java/app/Use.java": use, main: _cls("app", "Box", "empty"), **_IDLE})
    shas = [repo.commit("c1 Box without fill")]
    repo.write({main: _cls("app", "Box", "fill"), test: _cls("app", "Box", "other")})
    shas.append(repo.commit("c2 main Box gains fill; a test Box (sorts after) lacks it"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]],
                              project="jdup", label="java dup winner")
    _assert_incremental(reports, "java dup winner")
    run = "java://jdup/package/app.class.use.method.run()"
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[0], "jdup", run) == set()
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jdup", run) == {
        "java://jdup/package/app.class.box.method.fill()"}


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
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0]], project="jcase",
                              label="java case rename")
    _assert_incremental(reports, "java case rename")
    run = "java://jcase/package/app.class.use.method.run()"
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[0], "jcase", run) == {
        "java://jcase/package/app.class.foo.method.save()"}
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jcase", run) == {
        "java://jcase/package/other.class.foo.method.save()"}


# an untouched bystander, so a delta hop shows a cached file (`_assert_incremental`)
_IDLE = {"src/main/java/z/Idle.java": "package z;\n\npublic class Idle {\n    public void idle() {}\n}\n"}


def _full_targets(conn, repo, tmp_path, sha: str, project: str, method_id: str) -> set[str]:
    """CALLS targets of `method_id` in a fresh FULL ingest at `sha` -- the semantic oracle beside equality."""
    g = fresh_graph(conn, "jfull")
    try:
        ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", project)
        return _targets(g, method_id)
    finally:
        drop(g)


def test_qualified_placeholder_follows_the_duplicate_winner(tmp_path, falkordb_connection):
    """`app.Outer.Inner` and `app.OUTER.Inner` (case-different copies in src/main and src/test, one type id)
    arrive together. `new Inner()` under `import app.Outer.Inner` was on `extern://java/app.Outer.Inner#Inner`;
    full keeps src/main's spelling and drops the call (no constructor). The delta must seek that spelling."""
    repo = GitRepo.init(tmp_path / "repo")
    use = ("package q;\n\nimport app.Outer.Inner;\n\npublic class Use {\n    void run() {\n"
           "        new Inner();\n    }\n}\n")
    outer = "package app;\n\npublic class {name} {{\n    public static class Inner {{\n    }}\n}}\n"
    repo.write({"src/main/java/q/Use.java": use, **_IDLE})
    shas = [repo.commit("c1 no Outer: the import-qualified placeholder")]
    repo.write({"src/main/java/app/Outer.java": outer.format(name="Outer"),
                "src/test/java/app/OUTER.java": outer.format(name="OUTER")})
    shas.append(repo.commit("c2 add app.Outer (main) and app.OUTER (test): the placeholder is dropped"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]],
                              project="jdot", label="java dotted winner")
    _assert_incremental(reports, "java dotted winner")
    run = "java://jdot/package/q.class.use.method.run()"
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[0], "jdot", run) == {
        "extern://java/app.Outer.Inner#Inner"}
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jdot", run) == set()


def test_visibility_change_re_resolves_inherited_calls(tmp_path, falkordb_connection):
    """`Base.hide()` private -> public keeps its id and name, yet `child.hide()` now inherits it: the
    untouched caller must re-resolve (and back)."""
    repo = GitRepo.init(tmp_path / "repo")
    use = "package app;\n\npublic class Use {\n    void run(Child c) {\n        c.hide();\n    }\n}\n"
    base = "package app;\n\npublic class Base {{\n    {acc} void hide() {{}}\n}}\n"
    repo.write({"src/main/java/app/Use.java": use, "src/main/java/app/Child.java": _cls("app", "Child", extends="Base"),
                "src/main/java/app/Base.java": base.format(acc="private"), **_IDLE})
    shas = [repo.commit("c1 private Base.hide: not inherited, no edge")]
    repo.write({"src/main/java/app/Base.java": base.format(acc="public")})
    shas.append(repo.commit("c2 Base.hide public: c.hide binds it"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]],
                              project="jvis", label="java visibility")
    _assert_incremental(reports, "java visibility")
    run = "java://jvis/package/app.class.use.method.run(child)"
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[0], "jvis", run) == set()
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jvis", run) == {
        "java://jvis/package/app.class.base.method.hide()"}


def test_external_nested_new_follows_its_enclosing_type(tmp_path, falkordb_connection):
    """`new Outer.Inner()` is `extern://java/Outer.Inner#Inner` while no `Outer` exists. Adding a project
    `Outer` WITHOUT `Inner` makes it a missing member of a project type: no edge, and no placeholder left."""
    repo = GitRepo.init(tmp_path / "repo")
    use = "package app;\n\npublic class Use {\n    void make() {\n        new Outer.Inner();\n    }\n}\n"
    repo.write({"src/main/java/app/Use.java": use, **_IDLE})
    shas = [repo.commit("c1 no Outer: the placeholder")]
    repo.write({"src/main/java/app/Outer.java": _cls("app", "Outer", "other")})
    shas.append(repo.commit("c2 add app.Outer without Inner: no edge"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]],
                              project="jnew", label="java nested new")
    _assert_incremental(reports, "java nested new")
    make = "java://jnew/package/app.class.use.method.make()"
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[0], "jnew", make) == {_X + "Outer.Inner#Inner"}
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jnew", make) == set()


def test_case_variant_method_call_matches_full_when_its_type_is_cached(tmp_path, falkordb_connection):
    """`T` declares `run()` then `Run()` (one node, named `run`). A caller of `t.Run()` / `t.run()` added
    while `T.java` is cached resolves from the graph-seeded index exactly as a full resolve does."""
    repo = GitRepo.init(tmp_path / "repo")
    t = "package app;\n\npublic class T {\n    public void run() {}\n    public void Run() {}\n}\n"
    use = ("package app;\n\npublic class Use {\n    void a(T t) {\n        t.Run();\n    }\n"
           "    void b(T t) {\n        t.run();\n    }\n}\n")
    repo.write({"src/main/java/app/T.java": t, **_IDLE})
    shas = [repo.commit("c1 T only")]
    repo.write({"src/main/java/app/Use.java": use})
    shas.append(repo.commit("c2 callers of the cached T"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]],
                              project="jrun", label="java case-variant method")
    _assert_incremental(reports, "java case-variant method")
    p = "java://jrun/package/app.class."
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jrun", p + "use.method.a(t)") == set()
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jrun", p + "use.method.b(t)") == {
        p + "t.method.run()"}


def test_name_matched_calls_re_resolve_when_a_same_named_method_appears(tmp_path, falkordb_connection):
    """A call the resolver can only match by name -- on an inherited field (`settings.normalize()`), or
    a bare call to no method of its own type (`helper()`) -- is decided by every project method of that
    name. A NEW file adding a same-named method touches no edge of the untouched caller, yet a full resolve
    re-decides the call (here `Alpha` sorts first), so the delta must re-resolve the caller too (#1073)."""
    repo = GitRepo.init(tmp_path / "repo")
    base = "package app;\n\npublic class Base {\n    protected Settings settings;\n}\n"
    settings = "package app;\n\npublic class Settings {\n    public void normalize(int x) {}\n}\n"
    child = ("package app;\n\npublic class Child extends Base {\n    public void run() {\n"
             "        settings.normalize(1);\n        helper();\n    }\n}\n")
    alpha = ("package app;\n\npublic class Alpha {\n    public static void normalize(int x) {}\n"
             "    public static void helper() {}\n}\n")
    repo.write({"src/main/java/app/Base.java": base, "src/main/java/app/Settings.java": settings,
                "src/main/java/app/Child.java": child, **_IDLE})
    shas = [repo.commit("c1 settings.normalize binds the only normalize; helper() binds nothing")]
    repo.write({"src/main/java/app/Alpha.java": alpha})
    shas.append(repo.commit("c2 add Alpha with normalize and helper: the untouched caller re-decides both"))
    reports = walk_and_assert(falkordb_connection, repo, tmp_path / "cache", shas + [shas[0], shas[1]],
                              project="jname", label="java name match")
    _assert_incremental(reports, "java name match")
    run = "java://jname/package/app.class.child.method.run()"
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[0], "jname", run) == {
        "java://jname/package/app.class.settings.method.normalize(int)"}
    assert _full_targets(falkordb_connection, repo, tmp_path, shas[1], "jname", run) == {
        "java://jname/package/app.class.alpha.method.normalize(int)",
        "java://jname/package/app.class.alpha.method.helper()"}
