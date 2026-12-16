package auryn.junit;

import java.lang.instrument.Instrumentation;

/** Nothing to do: being a Java agent only puts this jar on the class path of every JVM the build
 * starts, where JUnit finds {@link Listener} and {@link Keep} through META-INF/services. */
public final class Agent {
    private Agent() {}

    public static void premain(String args, Instrumentation inst) {}
}
