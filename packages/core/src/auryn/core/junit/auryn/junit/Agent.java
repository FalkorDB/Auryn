package auryn.junit;

import java.io.File;
import java.lang.instrument.Instrumentation;
import java.util.jar.JarFile;

/** Being a Java agent puts this jar on the class path of every JVM the build starts, where JUnit
 * finds {@link Listener} and {@link Keep} through META-INF/services. With the project's packages as
 * its argument (`-javaagent:agent.jar=org.ex.*`), it also records the methods exceptions leave
 * (see {@link Wrap}): {@link Rec} goes on the bootstrap class path, from `rec.jar` beside this jar. */
public final class Agent {
    private Agent() {}

    public static void premain(String args, Instrumentation inst) {
        if (args == null || args.isEmpty() || System.getProperty("auryn.out") == null) {
            return;
        }
        try {
            File self = new File(Agent.class.getProtectionDomain().getCodeSource().getLocation().toURI());
            inst.appendToBootstrapClassLoaderSearch(new JarFile(new File(self.getParentFile(), "rec.jar")));
            inst.addTransformer(new Wrap(args));
        } catch (Exception e) {
            System.err.println("auryn: not recording the methods exceptions leave: " + e);
        }
    }
}
