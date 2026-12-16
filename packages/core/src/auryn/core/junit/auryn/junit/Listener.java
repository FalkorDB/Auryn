package auryn.junit;

import java.io.BufferedWriter;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;

import org.jacoco.agent.rt.IAgent;
import org.jacoco.agent.rt.RT;
import org.junit.platform.engine.TestExecutionResult;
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
 * analysis credits it to every test that ran code of that class.
 *
 * DIR receives, per JVM, `<id>.exec` (JaCoCo's format, one session per dump) and `<id>.events`:
 * `L id` for every test the plan lists, `F id` for a failed one, `S id` for a skipped one, and
 * `P method<TAB>id` for a method an exception left while the test ran (see {@link Wrap}).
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
                    if (t.isTest()) {
                        event('L', id(t));
                    }
                }
            }
            agent().reset();  // what ran before the first test (discovery) is no test's
            if (WRAPPED) {
                Rec.drain();
            }
        } catch (IOException | IllegalStateException e) {
            System.err.println("auryn: not recording coverage: " + e);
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
        String id = exec != null && t.isTest() ? id(t) : null;
        if (id != null) {
            running.merge(id, 1, Integer::sum);
            since.add(id);
        }
    }

    @Override
    public synchronized void executionSkipped(TestIdentifier t, String reason) {
        if (exec != null && t.isTest()) {
            event('S', id(t));
        }
    }

    @Override
    public synchronized void executionFinished(TestIdentifier t, TestExecutionResult result) {
        String id = exec != null && t.isTest() ? id(t) : null;
        if (id == null) {
            return;
        }
        if (result.getStatus() == TestExecutionResult.Status.FAILED) {
            event('F', id);
        } else if (result.getStatus() == TestExecutionResult.Status.ABORTED) {
            event('S', id);  // an assumption that didn't hold: skipped, not failed
        }
        running.merge(id, -1, Integer::sum);
        if (running.get(id) <= 0) {
            running.remove(id);
        }
        try {
            IAgent agent = agent();
            agent.setSessionId(String.join("\n", since));
            exec.write(agent.getExecutionData(true));
            exec.flush();
            if (WRAPPED) {  // the methods an exception left meanwhile, for the same tests
                for (String m : Rec.drain()) {
                    for (String t2 : since) {
                        events.write("P " + m + "\t" + t2 + "\n");
                    }
                }
                events.flush();
            }
        } catch (IOException e) {
            System.err.println("auryn: couldn't write coverage: " + e);
        }
        since = new LinkedHashSet<>(running.keySet());  // still running: they ran in the next interval too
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
            System.err.println("auryn: couldn't close coverage files: " + e);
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
            System.err.println("auryn: couldn't write a test event: " + e);
        }
    }

    private static IAgent agent() {
        return RT.getAgent();  // IllegalStateException: JaCoCo's agent is not loaded
    }
}
