package auryn.junit;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.nio.charset.StandardCharsets;
import java.util.ArrayDeque;
import java.util.Collections;
import java.util.Deque;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;

import org.jacoco.agent.rt.IAgent;
import org.jacoco.agent.rt.RT;
import org.junit.platform.engine.TestExecutionResult;
import org.junit.platform.engine.support.descriptor.MethodSource;
import org.junit.platform.launcher.TestExecutionListener;
import org.junit.platform.launcher.TestIdentifier;
import org.junit.platform.launcher.TestPlan;

/**
 * Records what each test executed, in the JVM the build tool runs the tests in. Registered through
 * META-INF/services, so it needs no change to the build: the jar is on the class path as a Java
 * agent (`-javaagent:`), next to JaCoCo's, and does nothing unless `-Dauryn.out=DIR` is set.
 *
 * When a test finishes, the execution data JaCoCo gathered since the last dump is written, as one
 * session named after the tests that ran meanwhile: one test when they run one at a time; every
 * test that overlapped it when the engine runs them in parallel (more tests credited, never fewer).
 * A class's static initializer runs once, during whichever test loads the class first: the
 * analysis credits it to every test that ran code of that class. What runs outside any test -- a
 * container's `@BeforeAll` and `@AfterAll`, its extensions -- is dumped when the container starts its
 * first test and when it finishes, and credited to every test under it.
 *
 * DIR receives, per JVM, `<id>.exec` (JaCoCo's format, one session per dump) and `<id>.events`:
 * `L id` for every test the plan lists, `R id` for an invocation that ran (passed or failed), `F id`
 * for a failed one, `S id` for a skipped or aborted one (a test whose every invocation was skipped
 * did not run), and `P method<TAB>id` for a method an exception left while the test ran (see
 * {@link Wrap}). A container that fails (its `@BeforeAll` or `@AfterAll`) fails every test under
 * it; one that is skipped skips them.
 */
public final class Listener implements TestExecutionListener {
    private static final String OUT = System.getProperty("auryn.out");
    /** Whether Agent installed Wrap (and Rec is on the bootstrap class path). */
    private static final boolean WRAPPED = wrapped();

    private static boolean wrapped() {
        try {
            Class.forName("auryn.junit.Rec", false, null);
            return true;
        } catch (ClassNotFoundException | LinkageError e) {
            return false;
        }
    }

    private TestPlan plan;
    private OutputStream exec;
    private Writer events;
    private final Map<String, Integer> running = new HashMap<>();
    private Set<String> since = new LinkedHashSet<>();
    /** The containers started and not yet finished, innermost last. */
    private final Deque<TestIdentifier> open = new ArrayDeque<>();
    /** The tests running now, by unique id: a container with one inside is not in setup or teardown. */
    private final Map<String, TestIdentifier> live = new HashMap<>();
    /** Whether a container started or finished since the last dump: container code may have run. */
    private boolean gap;

    @Override
    public synchronized void testPlanExecutionStarted(TestPlan testPlan) {
        if (OUT == null || exec != null) {
            return;
        }
        plan = testPlan;
        String name = UUID.randomUUID().toString();
        try {
            new File(OUT).mkdirs();
            exec = new FileOutputStream(new File(OUT, name + ".exec"));
            events = new BufferedWriter(new OutputStreamWriter(new FileOutputStream(new File(OUT, name + ".events")),
                    StandardCharsets.UTF_8));
            for (TestIdentifier root : testPlan.getRoots()) {
                for (TestIdentifier t : testPlan.getDescendants(root)) {
                    if (isTestOrMethod(t)) {  // a parameterized method too: listed even if it never runs
                        event('L', id(t));
                    }
                }
            }
            agent().reset();  // what ran before the first test (discovery) is no test's
            if (WRAPPED) {
                Rec.drain();
            }
        } catch (IOException | IllegalStateException e) {
            broken("not recording coverage", e);
            exec = null;
        }
    }

    @Override
    public synchronized void dynamicTestRegistered(TestIdentifier t) {
        if (exec != null && t.isTest()) {
            event('L', id(t));
        }
    }

    @Override
    public synchronized void executionStarted(TestIdentifier t) {
        if (exec == null) {
            return;
        }
        if (!t.isTest()) {
            dump();  // what ran before it, in the enclosing container
            open.addLast(t);
            gap = true;
            return;
        }
        if (gap) {
            dump();  // the container's own setup: @BeforeAll, a class's extensions
        }
        String id = id(t);
        live.put(t.getUniqueId(), t);
        if (id != null) {
            running.merge(id, 1, Integer::sum);
            since.add(id);
        }
    }

    @Override
    public synchronized void executionSkipped(TestIdentifier t, String reason) {
        if (exec == null) {
            return;
        }
        for (String id : t.isTest() ? Collections.singleton(id(t)) : under(t)) {
            event('S', id);  // a skipped container skips every test under it
        }
    }

    @Override
    public synchronized void executionFinished(TestIdentifier t, TestExecutionResult result) {
        if (exec == null) {
            return;
        }
        boolean failed = result.getStatus() == TestExecutionResult.Status.FAILED;
        if (!t.isTest()) {
            dump();  // the container's teardown: @AfterAll
            open.remove(t);
            gap = true;
            if (failed) {  // @BeforeAll or @AfterAll failed: so did every test under it
                for (String id : under(t)) {
                    event('F', id);
                    event('R', id);
                }
            } else if (result.getStatus() == TestExecutionResult.Status.ABORTED) {
                for (String id : under(t)) {
                    event('S', id);
                }
            } else if (isTestOrMethod(t) && !hasTests(t)) {
                event('R', id(t));  // a factory that made no test still ran; one that made tests has their outcomes
            }
            return;
        }
        String id = id(t);
        if (id == null) {
            live.remove(t.getUniqueId());
            return;
        }
        if (failed) {
            event('F', id);
        }
        // an assumption that didn't hold: skipped, not failed -- this invocation, not the method's others
        event(result.getStatus() == TestExecutionResult.Status.ABORTED ? 'S' : 'R', id);
        running.merge(id, -1, Integer::sum);
        if (running.get(id) <= 0) {
            running.remove(id);
        }
        dump();  // the test still counts as live: its class is not in teardown yet
        live.remove(t.getUniqueId());
    }

    /** Writes what ran since the last dump, as one session named after the tests it ran for: those
     * that ran meanwhile, and every test under each open container in its setup or teardown (no
     * open container and no running test inside it) -- with classes run in parallel, one class's
     * `@BeforeAll` can overlap another's test: both are credited, more tests rather than fewer. */
    private void dump() {
        Set<String> credit = new LinkedHashSet<>(since);
        for (TestIdentifier c : open) {
            if (idle(c)) {
                credit.addAll(under(c));
            }
        }
        gap = false;
        if (credit.isEmpty()) {
            return;  // nothing to credit it to: left for the next dump
        }
        try {
            IAgent agent = agent();
            agent.setSessionId(sessionName(credit));
            exec.write(agent.getExecutionData(true));
            exec.flush();
            if (WRAPPED) {  // the methods an exception left meanwhile, for the same tests
                for (String m : Rec.drain()) {
                    for (String t2 : credit) {
                        events.write("P " + m + "\t" + t2 + "\n");
                    }
                }
                events.flush();
            }
        } catch (IOException e) {
            broken("couldn't write coverage", e);  // the probes are reset: this interval is lost
        }
        since = new LinkedHashSet<>(running.keySet());  // still running: they ran in the next interval too
    }

    private int sessions;
    /** The longest session name written as is (`-Dauryn.sessionMax`, for tests). */
    private static final int SESSION_MAX = Integer.getInteger("auryn.sessionMax", 16000);

    /** A dump's session name: its tests' ids, or -- past what JaCoCo's format holds (a session id is
     * written with writeUTF: 64 KB), as when a container's setup counts for thousands of tests --
     * `@N`, with `K @N<TAB>id` lines in the events file naming them. */
    private String sessionName(Set<String> credit) throws IOException {
        String joined = String.join("\n", credit);
        if (joined.length() < SESSION_MAX) {
            return joined;
        }
        String key = "@" + (++sessions);
        for (String id : credit) {
            events.write("K " + key + "\t" + id + "\n");
        }
        events.flush();
        return key;
    }

    /** Whether neither another open container nor a running test is inside `c`: what runs now in
     * it is its own setup or teardown. */
    private boolean idle(TestIdentifier c) {
        for (TestIdentifier o : open) {
            if (inside(o, c)) {
                return false;
            }
        }
        for (TestIdentifier t : live.values()) {
            if (inside(t, c)) {
                return false;
            }
        }
        return true;
    }

    private boolean inside(TestIdentifier x, TestIdentifier c) {
        for (Optional<String> p = x.getParentId(); p.isPresent() && plan != null; ) {
            if (p.get().equals(c.getUniqueId())) {
                return true;
            }
            p = plan.getTestIdentifier(p.get()).getParentId();
        }
        return false;
    }

    /** Whether a test is under `c` (a template's invocations, once registered). */
    private boolean hasTests(TestIdentifier c) {
        if (plan != null) {
            for (TestIdentifier d : plan.getDescendants(c)) {
                if (d.isTest()) {
                    return true;
                }
            }
        }
        return false;
    }

    /** A test, or a method that is a container until it runs (parameterized, repeated, factory). */
    private static boolean isTestOrMethod(TestIdentifier t) {
        return t.isTest() || t.getSource().orElse(null) instanceof MethodSource;
    }

    /** The ids of the tests under a container (a dynamic container's: those registered so far), and
     * of the methods under it that make their tests as they run. */
    private Set<String> under(TestIdentifier c) {
        Set<String> ids = new LinkedHashSet<>();
        if (plan != null) {
            for (TestIdentifier d : plan.getDescendants(c)) {
                if (isTestOrMethod(d)) {
                    String id = id(d);
                    if (id != null) {
                        ids.add(id);
                    }
                }
            }
        }
        if (isTestOrMethod(c)) {
            ids.add(id(c));
        }
        ids.remove(null);
        return ids;
    }

    @Override
    public synchronized void testPlanExecutionFinished(TestPlan testPlan) {
        if (exec == null || testPlan != plan) {
            return;
        }
        try {
            exec.close();
            events.close();
        } catch (IOException e) {
            broken("couldn't close coverage files", e);
        }
        exec = null;
    }

    /** The test's own id, or for a test with no method of its own (a dynamic test) its nearest
     * ancestor's: the factory method that made it. */
    private String id(TestIdentifier t) {
        for (TestIdentifier cur = t; cur != null; ) {
            String id = Ids.of(cur.getSource().orElse(null));
            if (id != null) {
                return id;
            }
            Optional<String> parent = cur.getParentId();
            cur = parent.isPresent() && plan != null ? plan.getTestIdentifier(parent.get()) : null;
        }
        return null;
    }

    private void event(char kind, String id) {
        if (id == null) {
            return;
        }
        try {
            events.write(kind + " " + id + "\n");
            events.flush();
        } catch (IOException e) {
            broken("couldn't write a test event", e);
        }
    }

    /** Leaves `DIR/<id>.broken`: the collector rejects a recording with one, rather than take a
     * test whose coverage or outcome was lost for a test that covered nothing. */
    static void broken(String what, Exception e) {
        System.err.println("auryn: " + what + ": " + e);
        try (Writer w = new OutputStreamWriter(new FileOutputStream(new File(OUT, UUID.randomUUID() + ".broken")),
                StandardCharsets.UTF_8)) {
            w.write(what + ": " + e + "\n");
        } catch (IOException e2) {
            System.err.println("auryn: couldn't mark the recording broken: " + e2);
        }
    }

    private static IAgent agent() {
        return RT.getAgent();  // IllegalStateException: JaCoCo's agent is not loaded
    }
}
