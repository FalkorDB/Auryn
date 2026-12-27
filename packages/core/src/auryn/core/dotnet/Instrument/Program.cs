// Auryn's .NET instrumenter. It rewrites the project's assemblies in place (their originals are kept
// in a backup folder, for Auryn to put back) so that every method that has source lines in the
// repository calls Auryn.Coverage.Probe.Hit(id) when it starts. A method is the unit: Auryn credits
// a test with whole functions, so which of a method's lines ran adds nothing it uses.
//
//   Auryn.Coverage.Instrument <repo root> <manifest out> <backup dir> <folder>...
//
// Every .dll in the folders with symbols (a .pdb beside it, or embedded) whose sources are in the
// repository is instrumented. A copy of the same build in another folder (one assembly copied to
// several test projects' outputs) gets the same bytes, so a probe id means one method everywhere.
// The manifest maps each id to its source file and lines; the backup folder's `backups.txt` lists
// "backup<TAB>original" per file replaced.

using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using Mono.Cecil;
using Mono.Cecil.Cil;

internal static class Program
{
    private const int Hidden = 0xfeefee;

    private static int Main(string[] args)
    {
        if (args.Length < 4)
        {
            Console.Error.WriteLine("usage: Auryn.Coverage.Instrument <repo root> <manifest> <backup dir> <folder>...");
            return 2;
        }
        string root = Path.GetFullPath(args[0]);
        string manifest = args[1];
        string backups = args[2];
        Directory.CreateDirectory(backups);
        var docs = new List<string>();
        var docIndex = new Dictionary<string, int>();
        var probes = new List<KeyValuePair<int, SortedSet<int>>>();
        var done = new Dictionary<Guid, string>();  // mvid -> the instrumented file, to copy
        var log = new StreamWriter(Path.Combine(backups, "backups.txt"), append: true);
        int instrumented = 0, copied = 0;
        var symbols = new HashSet<string>(StringComparer.Ordinal);  // assemblies read with their symbols
        foreach (string folder in args.Skip(3).Select(Path.GetFullPath).Distinct())
        {
            foreach (string dll in Directory.GetFiles(folder, "*.dll").OrderBy(f => f, StringComparer.Ordinal))
            {
                if (Path.GetFileName(dll) == "Auryn.Coverage.Tracker.dll")
                {
                    continue;
                }
                Guid mvid;
                try
                {
                    using (var m = ModuleDefinition.ReadModule(dll))
                    {
                        mvid = m.Mvid;
                        if (m.AssemblyReferences.Any(r => r.Name == "Auryn.Coverage.Tracker"))
                        {
                            Console.Error.WriteLine($"{dll} is instrumented already (left from an interrupted recording): rebuild it");
                            return 3;
                        }
                    }
                }
                catch (BadImageFormatException)
                {
                    continue;  // a native library
                }
                string pdb = Path.ChangeExtension(dll, ".pdb");
                if (done.TryGetValue(mvid, out string first))
                {
                    if (first != null)
                    {
                        Backup(dll, backups, log);
                        File.Copy(first, dll, true);
                        if (File.Exists(Path.ChangeExtension(first, ".pdb")) && File.Exists(pdb))
                        {
                            Backup(pdb, backups, log);
                            File.Copy(Path.ChangeExtension(first, ".pdb"), pdb, true);
                        }
                        copied++;
                    }
                    continue;
                }
                done[mvid] = Instrument(dll, root, backups, log, docs, docIndex, probes, symbols) ? dll : null;
                if (done[mvid] != null)
                {
                    instrumented++;
                }
            }
        }
        log.Dispose();
        using (var w = new StreamWriter(manifest, false, new UTF8Encoding(false)))
        {
            // {"docs": [path, ...], "probes": [[doc, line, line, ...], ...]}, a probe's index its id
            w.Write("{\"docs\":[");
            w.Write(string.Join(",", docs.Select(Json)));
            w.Write("],\"probes\":[");
            for (int i = 0; i < probes.Count; i++)
            {
                if (i > 0)
                {
                    w.Write(',');
                }
                w.Write('[');
                w.Write(probes[i].Key);
                foreach (int line in probes[i].Value)
                {
                    w.Write(',');
                    w.Write(line);
                }
                w.Write(']');
            }
            w.Write("]}");
        }
        Console.WriteLine($"instrumented {instrumented} assemblies ({copied} copies), {probes.Count} methods");
        // which had symbols, tab-separated, for the caller to check the applications' project references against
        Console.WriteLine("with symbols:\t" + string.Join("\t", symbols.OrderBy(f => f, StringComparer.Ordinal)));
        return 0;
    }

    private static bool Instrument(string dll, string root, string backups, StreamWriter log, List<string> docs,
                                   Dictionary<string, int> docIndex, List<KeyValuePair<int, SortedSet<int>>> probes,
                                   HashSet<string> symbols)
    {
        ModuleDefinition module;
        // the writer resolves the types of constants (an enum's): from the folder, then the runtime;
        // disposed with the module, so no file it opened stays open for the copies to replace
        var resolver = new DefaultAssemblyResolver();
        resolver.AddSearchDirectory(Path.GetDirectoryName(dll));
        resolver.AddSearchDirectory(Path.GetDirectoryName(typeof(object).Assembly.Location));
        try
        {
            module = ModuleDefinition.ReadModule(dll, new ReaderParameters
            {
                ReadSymbols = true, InMemory = true, ThrowIfSymbolsAreNotMatching = false, AssemblyResolver = resolver,
            });
        }
        catch (Exception e) when (e is SymbolsNotFoundException || e is SymbolsNotMatchingException || e is BadImageFormatException)
        {
            resolver.Dispose();
            return false;  // no symbols: no source lines to credit
        }
        using (resolver)
        using (module)
        {
            if (!module.HasSymbols)
            {
                return false;
            }
            symbols.Add(Path.GetFileName(dll));  // read with its symbols: rewritten, or with no method of the repository to
            var tracker = new AssemblyNameReference("Auryn.Coverage.Tracker", new Version(0, 0, 0, 0));
            var probeType = new TypeReference("Auryn.Coverage", "Probe", module, tracker);
            var hit = new MethodReference("Hit", module.TypeSystem.Void, probeType) { HasThis = false };
            hit.Parameters.Add(new ParameterDefinition(module.TypeSystem.Int32));
            var resolved = new Dictionary<string, string>();
            bool any = false;
            foreach (TypeDefinition type in AllTypes(module))
            {
                foreach (MethodDefinition method in type.Methods)
                {
                    if (!method.HasBody || !method.DebugInformation.HasSequencePoints)
                    {
                        continue;
                    }
                    var lines = new SortedSet<int>();
                    string doc = null;
                    foreach (SequencePoint sp in method.DebugInformation.SequencePoints)
                    {
                        if (sp.IsHidden || sp.StartLine == Hidden)
                        {
                            continue;
                        }
                        string url = sp.Document.Url;
                        if (!resolved.TryGetValue(url, out string rel))
                        {
                            rel = resolved[url] = InRepo(url, root);
                        }
                        if (rel == null)
                        {
                            continue;
                        }
                        doc = doc ?? rel;
                        if (rel != doc)
                        {
                            continue;  // a method's lines are in one file (a #line directive aside)
                        }
                        for (int l = sp.StartLine; l <= Math.Max(sp.StartLine, sp.EndLine); l++)
                        {
                            lines.Add(l);
                        }
                    }
                    if (doc == null)
                    {
                        continue;
                    }
                    if (!any)
                    {
                        module.AssemblyReferences.Add(tracker);
                        any = true;
                    }
                    if (!docIndex.TryGetValue(doc, out int d))
                    {
                        d = docIndex[doc] = docs.Count;
                        docs.Add(doc);
                    }
                    int id = probes.Count;
                    probes.Add(new KeyValuePair<int, SortedSet<int>>(d, lines));
                    ILProcessor il = method.Body.GetILProcessor();
                    Instruction start = method.Body.Instructions[0];
                    il.InsertBefore(start, il.Create(OpCodes.Ldc_I4, id));
                    il.InsertBefore(start, il.Create(OpCodes.Call, hit));
                }
            }
            if (!any)
            {
                return false;
            }
            module.Attributes &= ~ModuleAttributes.StrongNameSigned;
            // written beside, then moved over the original: a failed write leaves the build as it was
            string tmp = Path.Combine(backups, "w-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(tmp);
            string outDll = Path.Combine(tmp, Path.GetFileName(dll));
            module.Write(outDll, new WriterParameters { WriteSymbols = true });
            string pdb = Path.ChangeExtension(dll, ".pdb"), outPdb = Path.ChangeExtension(outDll, ".pdb");
            Backup(dll, backups, log);
            File.Copy(outDll, dll, true);
            if (File.Exists(pdb) && File.Exists(outPdb))
            {
                Backup(pdb, backups, log);
                File.Copy(outPdb, pdb, true);
            }
            Directory.Delete(tmp, true);
        }
        return true;
    }

    private static IEnumerable<TypeDefinition> AllTypes(ModuleDefinition module)
    {
        var stack = new Stack<TypeDefinition>(module.Types);
        while (stack.Count > 0)
        {
            TypeDefinition t = stack.Pop();
            yield return t;
            foreach (TypeDefinition n in t.NestedTypes)
            {
                stack.Push(n);
            }
        }
    }

    // The source file, relative to the repository, or null for one outside it. A deterministic
    // build maps the repository's root to /_/ (PathMap), so /_/src/x.cs is src/x.cs.
    private static string InRepo(string url, string root)
    {
        string rel = null;
        string full = url.Replace('\\', '/');
        string r = root.Replace('\\', '/').TrimEnd('/') + "/";
        if (full.StartsWith(r, StringComparison.Ordinal))
        {
            rel = full.Substring(r.Length);
        }
        else if (full.StartsWith("/_/", StringComparison.Ordinal))
        {
            rel = full.Substring(3);
        }
        return rel != null && File.Exists(Path.Combine(root, rel)) ? rel : null;
    }

    private static void Backup(string file, string backups, StreamWriter log)
    {
        string dest = Path.Combine(backups, Guid.NewGuid().ToString("N") + Path.GetExtension(file));
        File.Copy(file, dest);
        log.WriteLine(dest + "\t" + file);
        log.Flush();
    }

    private static string Json(string s)
    {
        var b = new StringBuilder("\"");
        foreach (char c in s)
        {
            if (c == '"' || c == '\\')
            {
                b.Append('\\').Append(c);
            }
            else if (c < 0x20)
            {
                b.Append("\\u").Append(((int)c).ToString("x4"));
            }
            else
            {
                b.Append(c);
            }
        }
        return b.Append('"').ToString();
    }
}
