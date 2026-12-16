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
 * SPEC lists one `classes DIR` (compiled classes of the project: the only ones analyzed) or
 * `exec FILE` per line. OUT.json is `{"tests": {id: {"pkg/Source.java": [lines]}}}`, a source named
 * by its package path, as class files name it. A static initializer's lines go to every test that
 * ran code of its class. Each distinct (class, probes) pair is analyzed once.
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
        for (String line : Files.readAllLines(new File(args[0]).toPath(), StandardCharsets.UTF_8)) {
            if (line.startsWith("classes ")) {
                classDirs.add(new File(line.substring(8)));
            } else if (line.startsWith("exec ")) {
                execs.add(new File(line.substring(5)));
            }
        }
        Map<String, File> classFiles = new HashMap<>();
        for (File dir : classDirs) {
            index(dir, dir, classFiles);
        }

        // tests -> the (class, probes) they hit
        Map<String, List<ExecutionData>> byTest = new LinkedHashMap<>();
        for (File f : execs) {
            read(f, byTest, classFiles);
        }

        Map<String, Lines> cache = new ConcurrentHashMap<>();
        Map<String, ExecutionData> todo = new LinkedHashMap<>();
        for (List<ExecutionData> hits : byTest.values()) {
            for (ExecutionData d : hits) {
                todo.putIfAbsent(key(d), d);
            }
        }
        ExecutorService pool = Executors.newFixedThreadPool(Math.max(1, Runtime.getRuntime().availableProcessors()));
        List<Future<?>> jobs = new ArrayList<>();
        for (Map.Entry<String, ExecutionData> e : todo.entrySet()) {
            jobs.add(pool.submit(() -> {
                cache.put(e.getKey(), analyze(e.getValue(), classFiles.get(e.getValue().getName())));
                return null;
            }));
        }
        for (Future<?> j : jobs) {
            j.get();
        }
        pool.shutdown();

        Map<String, Set<Integer>> init = new HashMap<>();  // class -> its static initializer's lines
        for (Map.Entry<String, ExecutionData> e : todo.entrySet()) {
            Lines l = cache.get(e.getKey());
            if (l != null && l.init.length > 0) {
                Set<Integer> s = init.computeIfAbsent(e.getValue().getName(), k -> new TreeSet<>());
                for (int n : l.init) {
                    s.add(n);
                }
            }
        }

        try (Writer w = new OutputStreamWriter(new java.io.FileOutputStream(args[1]), StandardCharsets.UTF_8)) {
            w.write("{\"tests\": {");
            boolean firstTest = true;
            for (Map.Entry<String, List<ExecutionData>> t : byTest.entrySet()) {
                Map<String, Set<Integer>> files = new LinkedHashMap<>();
                for (ExecutionData d : t.getValue()) {
                    Lines l = cache.get(key(d));
                    if (l == null) {
                        continue;
                    }
                    Set<Integer> s = files.computeIfAbsent(l.source, k -> new TreeSet<>());
                    for (int n : l.own) {
                        s.add(n);
                    }
                    s.addAll(init.getOrDefault(d.getName(), new TreeSet<>()));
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
            w.write("\n}}\n");
        }
    }

    private static void index(File root, File dir, Map<String, File> out) {
        File[] kids = dir.listFiles();
        if (kids == null) {
            return;
        }
        for (File f : kids) {
            if (f.isDirectory()) {
                index(root, f, out);
            } else if (f.getName().endsWith(".class")) {
                String rel = root.toPath().relativize(f.toPath()).toString().replace(File.separatorChar, '/');
                out.putIfAbsent(rel.substring(0, rel.length() - ".class".length()), f);
            }
        }
    }

    private static void read(File f, Map<String, List<ExecutionData>> byTest, Map<String, File> classFiles)
            throws IOException {
        try (InputStream in = new BufferedInputStream(new FileInputStream(f))) {
            ExecutionDataReader r = new ExecutionDataReader(in);
            String[][] tests = {new String[0]};
            r.setSessionInfoVisitor(info -> tests[0] = info.getId().isEmpty() ? new String[0] : info.getId().split("\n"));
            r.setExecutionDataVisitor(d -> {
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

    private static Lines analyze(ExecutionData d, File classFile) throws IOException {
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
            String pkg = c.getPackageName();
            String source = (pkg.isEmpty() ? "" : pkg + "/") + c.getSourceFileName();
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
