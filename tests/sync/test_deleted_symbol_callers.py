"""A symbol other projects refer to is deleted, alone or with its file, then comes back.

A delete takes a node's edges along, so the other project's reference has to go back to the `extern://`
placeholder first (core linkage.demote_removed), whichever sync engine the language uses."""

import pytest

from auryn.core.graph_client import GraphWriter

from ._helpers import GitRepo, ingest_repo
from .test_delta_cross_repo import _walk_multi

_SPM = 'import PackageDescription\nlet package = Package(name: "{0}", targets: [.target(name: "{0}")])\n'

# lang -> (repo B, which calls repo A's symbol; A's other files; the file of the symbol; its text; that without it)
_LANGS = {
    "bash": ({"b.sh": "go() { pay; }\n"}, {"k.sh": "keep() { :; }\n"},
             "a.sh", "pay() { :; }\n", "other() { :; }\n"),
    "csharp": ({"B.cs": "namespace B { public class Use { public void Go() { Pay.Run(); } } }\n"},
               {"K.cs": "public class K {}\n"}, "A.cs", "public class Pay { public static void Run() {} }\n",
               "public class Pay { public static void Other() {} }\n"),
    "julia": ({"b.jl": "module B\nusing A\ngo() = A.pay()\nend\n"}, {"k.jl": "keep() = 1\n"},
              "a.jl", "module A\npay() = 1\nend\n", "module A\nother() = 1\nend\n"),
    "kotlin": ({"b.kt": "package b\n\nimport a.Pay\n\nclass U { fun go(p: Pay) { p.run() } }\n"},
               {"k.kt": "package a\n\nclass K\n"},
               "a.kt", "package a\n\nclass Pay { fun run() {} }\n", "package a\n\nclass Pay { fun other() {} }\n"),
    "php": ({"b.php": "<?php\nnamespace B;\nuse A\\Pay;\nclass U { function go() { Pay::run(); } }\n"},
            {"k.php": "<?php\nnamespace A;\nclass K {}\n"},
            "a.php", "<?php\nnamespace A;\nclass Pay { public static function run() {} }\n",
            "<?php\nnamespace A;\nclass Pay { public static function other() {} }\n"),
    "ruby": ({"b.rb": "class U\n  def go\n    Pay.run\n  end\nend\n"}, {"k.rb": "class K\nend\n"},
             "a.rb", "class Pay\n  def self.run\n  end\nend\n", "class Pay\n  def self.other\n  end\nend\n"),
    "swift": ({"Package.swift": _SPM.format("B"), "Sources/B/b.swift": "import A\n\nfunc go() { A.pay() }\n"},
              {"Package.swift": _SPM.format("A"), "Sources/A/k.swift": "public func keep() {}\n"},
              "Sources/A/a.swift", "public func pay() {}\n", "public func other() {}\n"),
    "tcl": ({"b.tcl": "proc go {} { pay }\n"}, {"k.tcl": "proc keep {} {}\n"},
            "a.tcl", "proc pay {} {}\n", "proc other {} {}\n"),
}

_FN = "def pay():\n    pass\n"
# what repo B does with repo A's symbol -> (B's module, the file of the symbol, its text)
_PYTHON = {
    "call": ("from repo_a.a import pay\n\ndef go():\n    pay()\n", "repo_a/a.py", _FN),
    "reference": ("from repo_a.a import pay\n\ndef go(run):\n    run(pay)\n", "repo_a/a.py", _FN),
    "module": ("import repo_a.a\n\ndef go():\n    repo_a.a.pay()\n", "repo_a/a.py", _FN),
    "package": ("from pays import pay\n\ndef go():\n    pay()\n", "pays/__init__.py", _FN),
    "class": ("from repo_a.a import Pay\n\ndef go():\n    Pay()\n", "repo_a/a.py", "class Pay:\n    pass\n"),
    "method": ("from repo_a.a import Pay\n\ndef go():\n    Pay.run()\n", "repo_a/a.py",
               "class Pay:\n    @staticmethod\n    def run():\n        pass\n"),
}
for name, (b_py, path, text) in _PYTHON.items():
    _LANGS[f"python {name}"] = ({"repo_b/__init__.py": "", "repo_b/b.py": b_py}, {"repo_a/__init__.py": ""},
                                path, text, "x = 1\n")


@pytest.mark.parametrize("deleted", ["symbol", "file", "last file"])
@pytest.mark.parametrize("case", _LANGS)
def test_other_projects_keep_their_calls_to_a_deleted_symbol(case, deleted, tmp_path, falkordb_connection):
    b_files, others, path, text, without = _LANGS[case]
    a, b = GitRepo.init(tmp_path / "repo_a"), GitRepo.init(tmp_path / "repo_b")
    b_sha = b.write(b_files).commit("b")
    there = a.write({"README.md": "a\n", **({} if deleted == "last file" else others), path: text}).commit("there")
    if deleted == "symbol":
        a.write({path: without})
    else:
        (a.root / path).unlink()
    gone = a.commit("gone")
    back = a.write({path: text}).commit("back")
    _walk_multi(falkordb_connection, tmp_path / "cache", [(b, "repo_b"), (a, "repo_a")],
                [{"repo_a": sha, "repo_b": b_sha} for sha in (there, gone, back)], label=f"{case}, {deleted} deleted")


@pytest.mark.parametrize("gone", [["repo_a/impl.py"], ["repo_a/impl.py", "repo_a/__init__.py"]], ids=["module", "package"])
def test_a_call_through_a_re_export_goes_back_to_the_name_it_used(gone, tmp_path, falkordb_connection):
    """`repo_a/__init__.py` re-exports `pay` from a module that goes, alone or with the package: the call is
    to `repo_a.pay` again, never to `repo_a.impl.pay`, so it stays there when only the module comes back. A
    direct call beside it keeps its own line."""
    a, b = GitRepo.init(tmp_path / "repo_a"), GitRepo.init(tmp_path / "repo_b")
    b_sha = b.write({"repo_b/__init__.py": "", "repo_b/b.py":
                     "from repo_a import pay\nfrom repo_a.impl import pay as direct\n\ndef go():\n    pay()\n\n"
                     "def both():\n    pay()\n    direct()\n"}).commit("b")
    there = a.write({"README.md": "a\n", "repo_a/__init__.py": "from .impl import pay\n", "repo_a/impl.py": _FN}).commit("there")
    for path in gone:
        (a.root / path).unlink()
    gone_sha = a.commit("gone")
    module_only = a.write({"repo_a/__init__.py": "", "repo_a/impl.py": _FN}).commit("back, not re-exported")
    impl, alias = "python://repo_a/module/repo_a.impl.func.pay()", "extern://python/repo_a::pay"
    graph = falkordb_connection.select_graph(f"reexport_{tmp_path.name}")

    def sync(repo, name, sha):
        ingest_repo(GraphWriter(graph), repo, sha, tmp_path / "cache", name)
        return sorted(graph.ro_query("MATCH (c)-[e:CALLS]->(n) RETURN c.name, n.id, e.lines").result_set)

    try:
        sync(b, "repo_b", b_sha)
        assert sync(a, "repo_a", there) == [["both", impl, [8, 9]], ["go", impl, [5]]]
        direct = "extern://python/repo_a.impl::pay"
        assert sync(a, "repo_a", gone_sha) == [["both", direct, [9]], ["both", alias, [8]], ["go", alias, [5]]]
        assert graph.ro_query("MATCH (n:Function) WHERE n.id STARTS WITH 'extern://' RETURN n.qualified_name, n.module "
                              "ORDER BY n.qualified_name").result_set == [["repo_a.impl.pay", "repo_a.impl"], ["repo_a.pay", "repo_a"]]
        assert sync(a, "repo_a", module_only) == [["both", alias, [8]], ["both", impl, [9]], ["go", alias, [5]]]
        assert sync(a, "repo_a", there) == [["both", impl, [8, 9]], ["go", impl, [5]]]
    finally:
        graph.delete()
