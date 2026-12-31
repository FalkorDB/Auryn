"""A change to a Roslyn source generator or analyzer (code the compiler runs, which no test's
coverage names) forces the whole suite, as a build file does."""
import subprocess

from auryn.core import dotnet_tools, impact, test_impact

FILES = {
    # says it is one
    "src/Gen/Gen.csproj": "<Project><PropertyGroup><IsRoslynComponent>true</IsRoslynComponent></PropertyGroup>"
                          "<ItemGroup><Compile Include=\"..\\Shared\\Names.cs\" Link=\"Names.cs\" /></ItemGroup></Project>",
    "src/Gen/Emit.cs": "class Emit {}\n",
    "src/Shared/Names.cs": "class Names {}\n",
    # referenced as an analyzer, through an MSBuild property
    "src/Lint/Lint.csproj": "<Project />",
    "src/Lint/Rule.cs": "class Rule {}\n",
    "Directory.Build.targets": "<Project><ItemGroup><ProjectReference Include=\"$(Root)src\\Lint\\Lint.csproj\" "
                               "OutputItemType=\"Analyzer\" ReferenceOutputAssembly=\"false\" /></ItemGroup></Project>",
    # packs itself as an analyzer
    "src/Pack/Pack.csproj": "<Project><ItemGroup><None Include=\"x.dll\" Pack=\"true\" PackagePath=\"analyzers/dotnet/cs\" />"
                            "</ItemGroup></Project>",
    "src/Pack/A.cs": "class A {}\n",
    # the same markers as child elements; and markers commented out, which say nothing
    "src/Child/Child.csproj": "<Project><ItemGroup><None Include=\"x.dll\"><PackagePath>analyzers/dotnet/cs</PackagePath>"
                              "</None></ItemGroup></Project>",
    "src/Child/C.cs": "class C {}\n",
    "src/Ref/Ref.csproj": "<Project />",
    "src/Ref/R.cs": "class R {}\n",
    "src/Use/Use.csproj": "<Project><ItemGroup><ProjectReference Include=\"..\\Ref\\Ref.csproj\">"
                          "<OutputItemType>Analyzer</OutputItemType></ProjectReference></ItemGroup></Project>",
    "src/Old/Old.csproj": "<Project><!-- <IsRoslynComponent>true</IsRoslynComponent> --></Project>",
    "src/Old/O.cs": "class O {}\n",
    # a marker with attributes; linked sources as a list and as a pattern
    "src/Cond/Cond.csproj": "<Project><PropertyGroup><IsRoslynComponent Condition=\"'$(X)' == ''\">true"
                            "</IsRoslynComponent></PropertyGroup><ItemGroup>"
                            "<Compile Include=\"..\\Common\\One.cs;..\\Common\\Two.cs\" />"
                            "<Compile Include=\"..\\Glob\\**\\*.cs\" /></ItemGroup></Project>",
    "src/Cond/K.cs": "class K {}\n",
    "src/Common/One.cs": "class One {}\n",
    "src/Common/Two.cs": "class Two {}\n",
    "src/Glob/deep/G.cs": "class G {}\n",
    "src/Glob/Top.cs": "class Top {}\n",
    # two analyzers in one reference's item list
    "src/Two/Two.csproj": "<Project><ItemGroup><ProjectReference Include=\"..\\X\\X.csproj;..\\Y\\Y.csproj\" "
                          "OutputItemType=\"Analyzer\" /></ItemGroup></Project>",
    "src/X/X.csproj": "<Project />",
    "src/X/X.cs": "class X {}\n",
    "src/Y/Y.csproj": "<Project />",
    "src/Y/Y.cs": "class Y {}\n",
    # an ordinary library, and a project nested in a generator's folder
    "src/Lib/Lib.csproj": "<Project><ItemGroup><ProjectReference Include=\"..\\Gen\\Gen.csproj\" /></ItemGroup></Project>",
    "src/Lib/Calc.cs": "class Calc {}\n",
    "src/Gen/Samples/Samples.csproj": "<Project />",
    "src/Gen/Samples/S.cs": "class S {}\n",
}


def _repo(tmp_path):
    for path, text in FILES.items():
        f = tmp_path / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
                   check=True)
    return str(tmp_path)


def test_build_time_projects_by_their_own_word_an_analyzer_reference_or_their_packing(tmp_path):
    root = _repo(tmp_path)
    found, linked = dotnet_tools.build_time_files(sorted(FILES), lambda p: FILES.get(p))
    assert found == {"src/Gen/Gen.csproj", "src/Lint/Lint.csproj", "src/Pack/Pack.csproj", "src/Child/Child.csproj",
                     "src/Ref/Ref.csproj", "src/Cond/Cond.csproj", "src/X/X.csproj", "src/Y/Y.csproj"}
    assert linked == {"src/Shared/Names.cs", "src/Common/One.cs", "src/Common/Two.cs", "src/Glob/deep/G.cs",
                      "src/Glob/Top.cs"}  # `**/` is no folder too
    changed = {p: [(1, 1)] for p in FILES if p.endswith(".cs")}
    got = test_impact._build_time_changes(changed, root, root, impact.DiffSides("", None, None, False))
    assert set(got) == {"src/Gen/Emit.cs", "src/Shared/Names.cs", "src/Lint/Rule.cs", "src/Pack/A.cs", "src/Child/C.cs",
                        "src/Ref/R.cs", "src/Cond/K.cs", "src/Common/One.cs", "src/Common/Two.cs",
                        "src/Glob/deep/G.cs", "src/Glob/Top.cs", "src/X/X.cs", "src/Y/Y.cs"}
    assert set(got.values()) == {"a build-time code generator/analyzer"}
    # the ordinary library and the project nested in the generator's folder are compiled as usual


def test_no_dotnet_change_or_no_repository_looks_no_further(tmp_path):
    root = _repo(tmp_path)
    assert test_impact._build_time_changes({"src/Gen/Gen.csproj": [(1, 1)]}, root, root, None) == {}
    assert test_impact._build_time_changes({"src/Gen/Emit.cs": [(1, 1)]}, root, None, None) == {}


def test_a_source_moved_out_of_a_generator_counts_by_its_old_path(tmp_path):
    root = _repo(tmp_path)
    side = lambda diff: impact.DiffSides(diff)  # base HEAD: the old side's projects
    moved = "diff --git a/src/Gen/Emit.cs b/src/Lib/Emit.cs\n--- a/src/Gen/Emit.cs\n+++ b/src/Lib/Emit.cs\n"
    assert set(test_impact._build_time_changes({"src/Lib/Emit.cs": [(1, 1)]}, root, root, side(moved))) == {
        "src/Gen/Emit.cs"}
    renamed = "diff --git a/src/Gen/Emit.cs b/src/Lib/Emit.cs\nsimilarity index 100%\nrename from src/Gen/Emit.cs\n" \
              "rename to src/Lib/Emit.cs\n"
    assert set(test_impact._build_time_changes({}, root, root, side(renamed))) == {"src/Gen/Emit.cs"}
    # ...and one moved into a generator, hunk or not, by its new path
    into = "diff --git a/src/Lib/Calc.cs b/src/Gen/Calc.cs\nsimilarity index 100%\nrename from src/Lib/Calc.cs\n" \
           "rename to src/Gen/Calc.cs\n"
    assert set(test_impact._build_time_changes({}, root, root, side(into))) == {"src/Gen/Calc.cs"}
    # a linked source deleted with its include: the old side's project compiled it
    (tmp_path / "src/Shared/Names.cs").unlink()
    (tmp_path / "src/Gen/Gen.csproj").write_text("<Project><PropertyGroup><IsRoslynComponent>true</IsRoslynComponent>"
                                                 "</PropertyGroup></Project>")
    deleted = "diff --git a/src/Shared/Names.cs b/src/Shared/Names.cs\n--- a/src/Shared/Names.cs\n+++ /dev/null\n"
    assert set(test_impact._build_time_changes({}, root, root, side(deleted))) == {"src/Shared/Names.cs"}
    # a file edited in place that the selection left out (only comments) isn't brought back
    edited = "diff --git a/src/Gen/Emit.cs b/src/Gen/Emit.cs\n--- a/src/Gen/Emit.cs\n+++ b/src/Gen/Emit.cs\n"
    assert test_impact._build_time_changes({}, root, root, side(edited)) == {}
