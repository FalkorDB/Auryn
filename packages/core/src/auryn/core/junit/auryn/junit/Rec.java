package auryn.junit;

import java.util.ArrayList;
import java.util.Collections;
import java.util.Iterator;
import java.util.List;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

/**
 * The project methods an exception left since the last dump. Loaded from the bootstrap class path
 * (Agent appends its own small jar there), so the code {@link Wrap} adds to every project class
 * reaches this one class, whichever class loader loaded the project's.
 */
public final class Rec {
    private static final Set<String> PASSED = Collections.newSetFromMap(new ConcurrentHashMap<String, Boolean>());

    private Rec() {}

    /** Called by the handler Wrap adds around a method's body: an exception is leaving it. */
    public static void passed(String method) {
        PASSED.add(method);
    }

    public static List<String> drain() {
        List<String> out = new ArrayList<>();
        for (Iterator<String> it = PASSED.iterator(); it.hasNext(); ) {
            out.add(it.next());
            it.remove();
        }
        return out;
    }
}
