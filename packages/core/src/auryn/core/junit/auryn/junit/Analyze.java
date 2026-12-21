package auryn.junit;

import java.io.BufferedInputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.TreeSet;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

import org.jacoco.core.analysis.Analyzer;
import org.jacoco.core.analysis.CoverageBuilder;
import org.jacoco.core.analysis.IClassCoverage;
import org.jacoco.core.analysis.ICounter;
import org.jacoco.core.analysis.IMethodCoverage;
import org.jacoco.core.data.ExecutionData;
import org.jacoco.core.data.ExecutionDataReader;
import org.jacoco.core.data.ExecutionDataStore;

/**
 * Turns the sessions {@link Listener} wrote into the lines each test executed, by source file:
 *
 *   java -cp ... auryn.junit.Analyze SPEC OUT.json
 *
 * SPEC lists one `classes DIR` (compiled classes of the project: the only ones analyzed), `exec
 * FILE` or `events FILE` (the Listener's: `P` records, and `L` for the tests' classes), or `dump DIR`
 * (JaCoCo's classdumpdir: the bytes each class ran as) per line. A class whose bytes differ from its
 * compiled file -- rewritten after compiling, as a shadow jar's relocation does -- is analyzed from
 * the bytes it ran as, and credited to the class directory that compiled it.
 * OUT.json is `{"tests": {id: {"DIR!pkg/Source.java": [lines]}}, "classes": {testClass: ["DIR!pkg/Source.java"]}}`:
 * a source named by the class directory its class file came from and its package path, as class files
 * name it, so two modules' same-named classes stay apart; `classes` gives each test class's source file
 * (it need not be named after the class). A static initializer's lines go to every test that ran code
 * of its class. Each distinct (class, probes) pair is analyzed once.
 */
public final class Analyze {
    private Analyze() {}

    /** One class's executed lines: its own, and its static initializer's. */
    private static final class Lines {
        final String source;
        final int[] own;
        final int[] init;

        Lines(String source, int[] own, int[] init) {
            this.source = source;
            this.own = own;
            this.init = init;
        }
    }

    public static void main(String[] args) throws Exception {
        List<File> classDirs = new ArrayList<>();
        List<File> execs = new ArrayList<>();
        List<File> eventFiles = new ArrayList<>();
        List<File> dumpDirs = new ArrayList<>();
        for (String line : Files.readAllLines(new File(args[0]).toPath(), StandardCharsets.UTF_8)) {
            if (line.startsWith("classes ")) {
                classDirs.add(new File(line.substring(8)));
            } else if (line.startsWith("exec ")) {
                execs.add(new File(line.substring(5)));
            } else if (line.startsWith("events ")) {
                eventFiles.add(new File(line.substring(7)));
            } else if (line.startsWith("dump ")) {
                dumpDirs.add(new File(line.substring(5)));
            }
        }
        Map<String, List<File>> classFiles = new HashMap<>();
        Map<File, File> rootOf = new HashMap<>();
        for (File dir : classDirs) {
            index(dir, dir, classFiles, rootOf);
        }
        Map<File, Long> ids = new ConcurrentHashMap<>();

        // a long session's tests, named in the events file next to its exec file (see Listener)
        Map<String, List<String>> keyed = new HashMap<>();
        for (File f : eventFiles) {
            for (String line : Files.readAllLines(f.toPath(), StandardCharsets.UTF_8)) {
                int tab = line.indexOf('\t');
                if (line.startsWith("K ") && tab > 0) {
                    keyed.computeIfAbsent(f.getName().replace(".events", "") + line.substring(2, tab),
                            k -> new ArrayList<>()).add(line.substring(tab + 1));
                }
            }
        }
        // tests -> the (class, probes) they hit
        Map<String, List<ExecutionData>> byTest = new LinkedHashMap<>();
        for (File f : execs) {
            read(f, byTest, classFiles, keyed);
        }

        Map<String, List<Lines>> cache = new ConcurrentHashMap<>();
        Map<String, ExecutionData> todo = new LinkedHashMap<>();
        for (List<ExecutionData> hits : byTest.values()) {
            for (ExecutionData d : hits) {
                todo.putIfAbsent(key(d), d);
            }
        }
        ExecutorService pool = Executors.newFixedThreadPool(Math.max(1, Runtime.getRuntime().availableProcessors()));
        try {
            List<Future<?>> jobs = new ArrayList<>();
            for (Map.Entry<String, ExecutionData> e : todo.entrySet()) {
                jobs.add(pool.submit(() -> {
                    ExecutionData d = e.getValue();
                    // every class file with its id: two modules can compile byte-identical classes,
                    // and which one ran isn't recorded, so each is credited
                    List<Lines> found = new ArrayList<>();
                    for (File f : filesFor(d, classFiles, ids)) {
                        Lines l = analyze(d, f, rootOf.get(f));
                        if (l != null) {  // null: no debug info
                            found.add(l);
                        }
                    }
                    if (found.isEmpty()) {  // rewritten after compiling: the bytes it ran as
                        for (File f : dumpedFor(d, dumpDirs)) {
                            // which module's class was rewritten isn't recorded: each is credited,
                            // as byte-identical classes are -- more selected, never less
                            for (File root : rootsOf(d.getName(), classFiles, rootOf)) {
                                Lines l = analyze(d, f, root);
                                if (l != null) {
                                    found.add(l);
                                }
                            }
                        }
                    }
                    if (!found.isEmpty()) {
                        cache.put(e.getKey(), found);
                    } else {  // no class file with its id (rebuilt, transformed) or no debug info
                        UNMATCHED.add(d.getName());
                    }
                    return null;
                }));
            }
            for (Future<?> j : jobs) {
                j.get();
            }
        } finally {
            pool.shutdownNow();  // a failed job must not leave worker threads keeping the JVM alive
        }

        // tests -> the methods an exception left while they ran (JaCoCo shows none of their code run
        // when the exception came from a call they made): each method's first line, so it counts
        Map<String, Map<String, Set<Integer>>> passed = new HashMap<>();
        Map<String, Set<String>> passedOwners = new HashMap<>();  // test -> classes it left by an exception
        Map<String, List<String[]>> firstLines = new HashMap<>();
        Map<String, Set<String>> testClasses = new TreeMap<>();  // test class -> its source files
        for (File f : eventFiles) {
            for (String line : Files.readAllLines(f.toPath(), StandardCharsets.UTF_8)) {
                if (line.startsWith("L ")) {
                    String cls = line.substring(2);
                    int hash = cls.indexOf('#');
                    cls = hash < 0 ? cls : cls.substring(0, hash);
                    if (!testClasses.containsKey(cls)) {
                        testClasses.put(cls, sources(cls.replace('.', '/'), classFiles, rootOf));
                    }
                    continue;
                }
                int tab = line.indexOf('\t');
                if (!line.startsWith("P ") || tab < 0) {
                    continue;
                }
                String method = line.substring(2, tab);
                int paren = method.indexOf('(');
                int dot = paren < 0 ? -1 : method.lastIndexOf('.', paren);
                if (dot > 0) {
                    passedOwners.computeIfAbsent(line.substring(tab + 1), k -> new TreeSet<>()).add(method.substring(0, dot));
                }
                // every class file of that name: which one ran isn't recorded, so all are credited
                for (String[] at : firstLines.computeIfAbsent(method, m -> firstLine(m, classFiles, rootOf, dumpDirs))) {
                    passed.computeIfAbsent(line.substring(tab + 1), k -> new HashMap<>())
                            .computeIfAbsent(at[0], k -> new TreeSet<>()).add(Integer.parseInt(at[1]));
                }
            }
        }
        for (String t : passed.keySet()) {
            byTest.computeIfAbsent(t, k -> new ArrayList<>());
        }

        // class id, and class name -> its static initializer's lines, by source
        Map<Long, Map<String, Set<Integer>>> init = new HashMap<>();
        Map<String, Map<String, Set<Integer>>> initByName = new HashMap<>();
        for (Map.Entry<String, ExecutionData> e : todo.entrySet()) {
            for (Lines l : cache.getOrDefault(e.getKey(), new ArrayList<>())) {
                for (int n : l.init) {
                    init.computeIfAbsent(e.getValue().getId(), k -> new HashMap<>())
                            .computeIfAbsent(l.source, k -> new TreeSet<>()).add(n);
                    initByName.computeIfAbsent(e.getValue().getName(), k -> new HashMap<>())
                            .computeIfAbsent(l.source, k -> new TreeSet<>()).add(n);
                }
            }
        }

        try (Writer w = new OutputStreamWriter(new java.io.FileOutputStream(args[1]), StandardCharsets.UTF_8)) {
            w.write("{\"tests\": {");
            boolean firstTest = true;
            for (Map.Entry<String, List<ExecutionData>> t : byTest.entrySet()) {
                Map<String, Set<Integer>> files = new LinkedHashMap<>();
                for (ExecutionData d : t.getValue()) {
                    for (Lines l : cache.getOrDefault(key(d), new ArrayList<>())) {
                        Set<Integer> s = files.computeIfAbsent(l.source, k -> new TreeSet<>());
                        for (int n : l.own) {
                            s.add(n);
                        }
                    }
                    merge(files, init.get(d.getId()));
                }
                for (Map.Entry<String, Set<Integer>> p : passed.getOrDefault(t.getKey(), new HashMap<>()).entrySet()) {
                    files.computeIfAbsent(p.getKey(), k -> new TreeSet<>()).addAll(p.getValue());
                }
                // a class the test reached only through a method an exception left: its static
                // initializer ran for the test too (or before it, for another: as for every class)
                for (String owner : passedOwners.getOrDefault(t.getKey(), new TreeSet<>())) {
                    merge(files, initByName.get(owner));
                }
                w.write((firstTest ? "" : ",") + "\n" + str(t.getKey()) + ": {");
                firstTest = false;
                boolean firstFile = true;
                for (Map.Entry<String, Set<Integer>> f : files.entrySet()) {
                    if (f.getValue().isEmpty()) {
                        continue;
                    }
                    StringBuilder b = new StringBuilder();
                    for (int n : f.getValue()) {
                        b.append(b.length() == 0 ? "" : ",").append(n);
                    }
                    w.write((firstFile ? "" : ", ") + str(f.getKey()) + ": [" + b + "]");
                    firstFile = false;
                }
                w.write("}");
            }
            w.write("\n}, \"classes\": {");
            boolean firstClass = true;
            for (Map.Entry<String, Set<String>> c : testClasses.entrySet()) {
                StringBuilder b = new StringBuilder();
                for (String src : c.getValue()) {
                    b.append(b.length() == 0 ? "" : ", ").append(str(src));
                }
                w.write((firstClass ? "" : ",") + "\n" + str(c.getKey()) + ": [" + b + "]");
                firstClass = false;
            }
            w.write("\n}, \"unmatched\": [");
            boolean firstName = true;
            for (String n : UNMATCHED) {
                w.write((firstName ? "" : ", ") + str(n));
                firstName = false;
            }
            w.write("]}\n");
        }
    }

    /** {source, first line} of `owner.nameDesc` (as Wrap names a method) in each class file of that
     * name; none when the class is not the project's or the method has no line numbers. */
    private static List<String[]> firstLine(String method, Map<String, List<File>> classFiles, Map<File, File> rootOf,
                                            List<File> dumpDirs) {
        List<String[]> out = new ArrayList<>();
        int paren = method.indexOf('(');
        int dot = method.lastIndexOf('.', paren);
        if (paren < 0 || dot < 0) {
            return out;
        }
        String owner = method.substring(0, dot), name = method.substring(dot + 1, paren), desc = method.substring(paren);
        for (File f : classFiles.getOrDefault(owner, new ArrayList<>())) {
            String[] at = firstLine(f, owner, name, desc, rootOf.get(f));
            if (at != null) {
                out.add(at);
            }
        }
        // and every copy as it ran: an exception event names no class id, and a copy rewritten after
        // compiling (relocated types in its descriptor) may differ from the compiled one -- each
        // first line, credited to each class directory compiling that class: more, never less
        Set<String> seen = new java.util.HashSet<>();
        for (String[] at : out) {
            seen.add(at[0] + ":" + at[1]);
        }
        for (File f : dumpedAs(owner, dumpDirs)) {
            for (File root : rootsOf(owner, classFiles, rootOf)) {
                String[] at = firstLine(f, owner, name, desc, root);
                if (at != null && seen.add(at[0] + ":" + at[1])) {
                    out.add(at);
                }
            }
        }
        return out;
    }

    private static String[] firstLine(File f, String owner, String name, String desc, File root) {
        try (java.io.InputStream in = new java.io.FileInputStream(f)) {
            org.objectweb.asm.tree.ClassNode cn = new org.objectweb.asm.tree.ClassNode();
            new org.objectweb.asm.ClassReader(in).accept(cn, 0);
            if (cn.sourceFile == null) {
                return null;
            }
            for (org.objectweb.asm.tree.MethodNode mn : cn.methods) {
                if (!mn.name.equals(name) || !mn.desc.equals(desc)) {
                    continue;
                }
                int first = Integer.MAX_VALUE;
                for (org.objectweb.asm.tree.AbstractInsnNode n = mn.instructions.getFirst(); n != null; n = n.getNext()) {
                    if (n instanceof org.objectweb.asm.tree.LineNumberNode) {
                        first = Math.min(first, ((org.objectweb.asm.tree.LineNumberNode) n).line);
                    }
                }
                if (first == Integer.MAX_VALUE) {
                    return null;
                }
                int slash = owner.lastIndexOf('/');
                String pkg = slash < 0 ? "" : owner.substring(0, slash);
                return new String[] {source(root, pkg, cn.sourceFile), Integer.toString(first)};
            }
        } catch (IOException e) {
            return null;
        }
        return null;
    }

    /** `DIR!pkg/Source.java`: a source as the class directory DIR compiled it. */
    private static String source(File root, String pkg, String sourceFile) {
        return root.getPath() + "!" + (pkg.isEmpty() ? "" : pkg + "/") + sourceFile;
    }

    /** The source files of the class files named `name` (several when modules share a class name). */
    private static Set<String> sources(String name, Map<String, List<File>> classFiles, Map<File, File> rootOf) {
        Set<String> out = new TreeSet<>();
        for (File f : classFiles.getOrDefault(name, new ArrayList<>())) {
            try (java.io.InputStream in = new java.io.FileInputStream(f)) {
                org.objectweb.asm.tree.ClassNode cn = new org.objectweb.asm.tree.ClassNode();
                new org.objectweb.asm.ClassReader(in).accept(cn, org.objectweb.asm.ClassReader.SKIP_CODE);
                if (cn.sourceFile != null) {
                    int slash = name.lastIndexOf('/');
                    out.add(source(rootOf.get(f), slash < 0 ? "" : name.substring(0, slash), cn.sourceFile));
                }
            } catch (IOException e) {
                // unreadable: the test is placed by its class name instead
            }
        }
        return out;
    }

    private static void merge(Map<String, Set<Integer>> into, Map<String, Set<Integer>> from) {
        if (from != null) {
            for (Map.Entry<String, Set<Integer>> e : from.entrySet()) {
                into.computeIfAbsent(e.getKey(), k -> new TreeSet<>()).addAll(e.getValue());
            }
        }
    }

    /** The class files JaCoCo may have recorded `d` from: those with its name and its id. */
    private static List<File> filesFor(ExecutionData d, Map<String, List<File>> classFiles, Map<File, Long> ids)
            throws IOException {
        List<File> out = new ArrayList<>();
        for (File f : classFiles.getOrDefault(d.getName(), new ArrayList<>())) {
            Long id = ids.get(f);
            if (id == null) {
                id = org.jacoco.core.internal.data.CRC64.classId(Files.readAllBytes(f.toPath()));
                ids.put(f, id);
            }
            if (id == d.getId()) {
                out.add(f);
            }
        }
        return out;
    }

    /** The class as it ran, dumped by JaCoCo as `pkg/Name.<16 hex digits of its id>.class`. */
    private static List<File> dumpedFor(ExecutionData d, List<File> dumpDirs) {
        List<File> out = new ArrayList<>();
        String name = String.format("%s.%016x.class", d.getName(), d.getId());
        for (File dir : dumpDirs) {
            File f = new File(dir, name);
            if (f.isFile()) {
                out.add(f);
                break;  // the same id is the same bytes
            }
        }
        return out;
    }

    /** Every class directory compiling a class of that name. */
    private static Set<File> rootsOf(String name, Map<String, List<File>> classFiles, Map<File, File> rootOf) {
        Set<File> roots = new java.util.LinkedHashSet<>();
        for (File c : classFiles.getOrDefault(name, new ArrayList<>())) {
            roots.add(rootOf.get(c));
        }
        return roots;
    }

    /** Every dumped copy of class `name`, whatever its id (`pkg/Name.<id>.class`). */
    private static List<File> dumpedAs(String name, List<File> dumpDirs) {
        List<File> out = new ArrayList<>();
        int slash = name.lastIndexOf('/');
        String prefix = name.substring(slash + 1) + ".";
        for (File dir : dumpDirs) {
            File[] kids = new File(dir, slash < 0 ? "" : name.substring(0, slash)).listFiles();
            for (File f : kids == null ? new File[0] : kids) {
                String n = f.getName();
                if (n.startsWith(prefix) && n.endsWith(".class")
                        && n.substring(prefix.length(), n.length() - 6).matches("[0-9a-f]{16}")) {
                    out.add(f);
                }
            }
        }
        return out;
    }

    private static void index(File root, File dir, Map<String, List<File>> out, Map<File, File> rootOf) {
        File[] kids = dir.listFiles();
        if (kids == null) {
            return;
        }
        for (File f : kids) {
            if (f.isDirectory()) {
                index(root, f, out, rootOf);
            } else if (f.getName().endsWith(".class")) {
                String rel = root.toPath().relativize(f.toPath()).toString().replace(File.separatorChar, '/');
                // a multi-release build's `META-INF/versions/11/org/x/Foo.class` is class org/x/Foo too:
                // the run's CRC id picks which of them ran (see fileFor)
                rel = rel.replaceFirst("^META-INF/versions/\\d+/", "");
                out.computeIfAbsent(rel.substring(0, rel.length() - ".class".length()), k -> new ArrayList<>()).add(f);
                rootOf.put(f, root);
            }
        }
    }

    /** Classes that ran but whose class file isn't in any class directory read (a JDK or library
     * class -- or a project class built somewhere else, which collection rejects). */
    private static final Set<String> UNMATCHED = new java.util.concurrent.ConcurrentSkipListSet<>();

    private static void read(File f, Map<String, List<ExecutionData>> byTest, Map<String, List<File>> classFiles,
                             Map<String, List<String>> keyed) throws IOException {
        String jvm = f.getName().replace(".exec", "");
        try (InputStream in = new BufferedInputStream(new FileInputStream(f))) {
            ExecutionDataReader r = new ExecutionDataReader(in);
            String[][] tests = {new String[0]};
            r.setSessionInfoVisitor(info -> {
                String id = info.getId();
                List<String> named = id.startsWith("@") ? keyed.get(jvm + id) : null;
                tests[0] = named != null ? named.toArray(new String[0])
                        : id.isEmpty() ? new String[0] : id.split("\n");
            });
            r.setExecutionDataVisitor(d -> {
                if (d.hasHits() && !classFiles.containsKey(d.getName())) {
                    UNMATCHED.add(d.getName());  // ran, but its class file isn't one we read
                }
                if (d.hasHits() && classFiles.containsKey(d.getName())) {
                    for (String t : tests[0]) {
                        byTest.computeIfAbsent(t, k -> new ArrayList<>()).add(d);
                    }
                }
            });
            while (r.read()) {
                // every block: a header, a session, then that session's classes
            }
        }
        // a test that ran no project code still gets an entry: it ran, with no coverage
    }

    private static String key(ExecutionData d) {
        boolean[] probes = d.getProbes();
        char[] bits = new char[probes.length];
        for (int i = 0; i < probes.length; i++) {
            bits[i] = probes[i] ? '1' : '0';
        }
        return Long.toHexString(d.getId()) + ":" + new String(bits);
    }

    private static Lines analyze(ExecutionData d, File classFile, File root) throws IOException {
        ExecutionDataStore store = new ExecutionDataStore();
        store.put(new ExecutionData(d.getId(), d.getName(), d.getProbes().clone()));
        CoverageBuilder builder = new CoverageBuilder();
        try (InputStream in = new BufferedInputStream(new FileInputStream(classFile))) {
            new Analyzer(store, builder).analyzeClass(in, classFile.getPath());
        }
        for (IClassCoverage c : builder.getClasses()) {
            if (c.getSourceFileName() == null || c.getId() != d.getId()) {
                continue;  // no debug info, or the class file changed since the run
            }
            String source = source(root, c.getPackageName(), c.getSourceFileName());
            Set<Integer> init = new TreeSet<>();
            for (IMethodCoverage m : c.getMethods()) {
                if (m.getName().equals("<clinit>")) {
                    covered(m.getFirstLine(), m.getLastLine(), n -> m.getLine(n).getStatus(), init);
                }
            }
            Set<Integer> own = new TreeSet<>();
            covered(c.getFirstLine(), c.getLastLine(), n -> c.getLine(n).getStatus(), own);
            own.removeAll(init);
            return new Lines(source, ints(own), ints(init));
        }
        return null;
    }

    private interface Status {
        int of(int line);
    }

    private static void covered(int first, int last, Status status, Set<Integer> out) {
        if (first < 0) {
            return;
        }
        for (int n = first; n <= last; n++) {
            int s = status.of(n);
            if (s == ICounter.FULLY_COVERED || s == ICounter.PARTLY_COVERED) {
                out.add(n);
            }
        }
    }

    private static int[] ints(Set<Integer> s) {
        int[] a = new int[s.size()];
        int i = 0;
        for (int n : s) {
            a[i++] = n;
        }
        return a;
    }

    private static String str(String s) {
        StringBuilder b = new StringBuilder("\"");
        for (char c : s.toCharArray()) {
            if (c == '"' || c == '\\') {
                b.append('\\').append(c);
            } else if (c < 0x20) {
                b.append(String.format("\\u%04x", (int) c));
            } else {
                b.append(c);
            }
        }
        return b.append('"').toString();
    }
}
