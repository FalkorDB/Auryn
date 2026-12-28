package auryn.junit;

import org.junit.platform.engine.TestSource;
import org.junit.platform.engine.support.descriptor.ClassSource;
import org.junit.platform.engine.support.descriptor.MethodSource;

/** The id Auryn knows a JUnit Platform test by: `com.x.FooTest#method` (`Outer$Inner#method` for a
 * nested class). Every invocation of a parameterized, repeated or templated test shares its
 * method's id, so they are recorded, and later selected, as one test. */
final class Ids {
    private Ids() {}

    static String of(TestSource source) {
        if (source instanceof MethodSource) {
            MethodSource m = (MethodSource) source;
            return m.getClassName() + "#" + m.getMethodName();
        }
        if (source instanceof ClassSource) {  // an engine that runs a class as one test
            return ((ClassSource) source).getClassName();
        }
        return null;
    }
}
