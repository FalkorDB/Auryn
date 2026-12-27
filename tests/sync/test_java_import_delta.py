"""Delta-sync oracle for the Java calls an import decides: a statically imported method and `new` of an
imported or member type. Every hop changes what an UNTOUCHED caller's import means (the library type
becomes a project type, gains, loses or inherits the member or an overload that takes the call's
arguments, goes away again), so incremental == full
only holds if the delta re-resolves the caller."""

from __future__ import annotations

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, drop, fresh_graph, ingest_repo, lang_report, walk_and_assert

_USE = (
    "package app;\n\nimport static lib.Tools.build;\nimport lib.Client;\n\n"
    "public class Use extends Mid {\n    public void run() {\n"
    "        build();\n        new Client();\n        new Part();\n    }\n}\n"
)
_X = "extern://java/"


def _p(tail: str) -> str:
    return f"java://jimp/package/{tail}"


def _cls(pkg: str, name: str, body: str = "", extends: str = "") -> str:
    return f"package {pkg};\n\npublic class {name}{' extends ' + extends if extends else ''} {{\n{body}}}\n"


_BUILD = "    public static void build() {}\n"


def _build(repo: GitRepo) -> list[tuple[str, set[str]]]:
    """Each commit with what `Use.run` calls in a full ingest."""
    build, client, part = _X + "lib.Tools#build", _X + "lib.Client#Client", _p("app.class.part.method.part()")
    out = []

    def commit(message: str) -> None:
        out.append((repo.commit(message), {t for t in (build, client, part) if t is not None}))

    repo.write({
        "app/Use.java": _USE, "app/Mid.java": _cls("app", "Mid"), "app/Util.java": _cls("app", "Util", _BUILD),
        "app/Client.java": _cls("app", "Client", "    public Client() {}\n"),
        "app/Part.java": _cls("app", "Part", "    public Part() {}\n"),
        "app/Other.java": _cls("app", "Other"),
    })
    commit("c1 both imports are a library's, though app has a namesake of each")
    repo.write({"lib/Tools.java": _cls("lib", "Tools", _BUILD),
                "lib/Client.java": _cls("lib", "Client", "    public Client() {}\n")})
    build, client = _p("lib.class.tools.method.build()"), _p("lib.class.client.method.client()")
    commit("c2 the library's types join the project")
    repo.write({"lib/Tools.java": _cls("lib", "Tools")})
    build = None
    commit("c3 Tools loses build: no edge, and not app.Util.build")
    repo.write({"lib/Tools.java": _cls("lib", "Tools", extends="Root"), "lib/Root.java": _cls("lib", "Root", _BUILD)})
    build = _p("lib.class.root.method.build()")
    commit("c4 Tools inherits build")
    repo.write({"app/Mid.java": _cls("app", "Mid", "    static class Part {\n        Part() {}\n    }\n")})
    part = _p("app.class.mid.class.part.method.part()")
    commit("c5 the superclass gains a member type that hides app.Part")
    repo.rm("lib/Tools.java", "lib/Client.java", "lib/Root.java")
    build, client = _X + "lib.Tools#build", _X + "lib.Client#Client"
    commit("c6 the library's types leave again")
    # overloads: `build()` and `new Client()` pass no argument
    one = "(int n) {}\n"
    repo.write({"lib/Tools.java": _cls("lib", "Tools", "    public static void build" + one),
                "lib/Client.java": _cls("lib", "Client", "    public Client" + one)})
    build = client = None
    commit("c7 they return, but take an argument: no edge")
    repo.write({"lib/Tools.java": _cls("lib", "Tools", "    public static void build(int... n) {}\n"),
                "lib/Client.java": _cls("lib", "Client", "    public Client(int... n) {}\n")})
    build, client = _p("lib.class.tools.method.build(int)"), _p("lib.class.client.method.client(int)")
    commit("c8 varargs, under the same ids: both fit")
    repo.write({"lib/Tools.java": _cls("lib", "Tools", "    public static void build(int... n) {}\n" + _BUILD),
                "lib/Client.java": _cls("lib", "Client", "    public Client(int... n) {}\n    public Client() {}\n")})
    build, client = _p("lib.class.tools.method.build()"), _p("lib.class.client.method.client()")
    commit("c9 an overload with no parameter comes before varargs")
    # the caller's superclass (another file) gains, then loses, a member that hides the import
    repo.write({"app/Mid.java": _cls("app", "Mid", extends="Top"),
                "app/Top.java": _cls("app", "Top", _BUILD + "    public static class Client {\n        public Client() {}\n    }\n")})
    build, client = _p("app.class.top.method.build()"), _p("app.class.top.class.client.method.client()")
    part = _p("app.class.part.method.part()")
    commit("c10 an inherited method and member type hide the imports")
    repo.write({"app/Top.java": _cls("app", "Top", _BUILD + "    private static class Client {\n        public Client() {}\n    }\n")})
    client = _p("lib.class.client.method.client()")
    commit("c11 the member type turns private, so it isn't inherited")
    repo.write({"app/Top.java": _cls("app", "Top", "    public static void build(int n) {}\n")})
    build = None
    commit("c12 the inherited build takes an argument, and still hides the import")
    repo.write({"app/Top.java": _cls("app", "Top")})
    build = _p("lib.class.tools.method.build()")
    commit("c13 Top has no member of either name")
    return out


def test_imported_calls_bind_as_claimed(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    for sha, claim in _build(repo):
        g = fresh_graph(falkordb_connection, "jimpclaim")
        try:
            ingest_repo(GraphWriter(g), repo, sha, tmp_path / "cache", "jimp")
            rows = g.ro_query("MATCH ({id: $id})-[:CALLS]->(t) RETURN t.id", {"id": _p("app.class.use.method.run()")})
            assert {str(t) for (t,) in rows.result_set} == claim, sha
        finally:
            drop(g)


def test_imported_calls_incremental_equals_full(tmp_path, falkordb_connection):
    repo = GitRepo.init(tmp_path / "repo")
    shas = [sha for sha, _ in _build(repo)]
    for refs in (shas, shas[::-1]):
        reports = walk_and_assert(falkordb_connection, repo, tmp_path / f"cache-{refs[0][:7]}", refs, project="jimp")
        for report in reports[1:]:
            assert lang_report(report, "java").result.files_cached > 0  # a delta, not a rebuild
