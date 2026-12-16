package auryn.junit;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStreamWriter;
import java.io.Writer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.HashSet;
import java.util.Set;
import java.util.UUID;

import org.junit.platform.engine.FilterResult;
import org.junit.platform.engine.TestDescriptor;
import org.junit.platform.launcher.PostDiscoveryFilter;

/**
 * Runs only the tests listed in `-Dauryn.keep=FILE` (one id per line, as {@link Ids} makes them),
 * whatever the build tool: registered through META-INF/services, like {@link Listener}, and off
 * unless the property is set. Containers stay: JUnit drops the ones left with no test. With
 * `-Dauryn.out=DIR` it also lists every test it saw, kept or not, in `DIR/<id>.events` (`L id`):
 * the run's own plan holds only the kept ones.
 */
public final class Keep implements PostDiscoveryFilter {
    private static final Set<String> KEEP = load(System.getProperty("auryn.keep"));
    private static Writer listed;

    @Override
    public FilterResult apply(TestDescriptor d) {
        if (KEEP == null || !d.isTest()) {
            return FilterResult.included("Auryn keeps every test");
        }
        for (TestDescriptor cur = d; cur != null; cur = cur.getParent().orElse(null)) {
            String id = Ids.of(cur.getSource().orElse(null));
            if (id != null) {
                list(id);
                return KEEP.contains(id) ? FilterResult.included("selected by Auryn")
                        : FilterResult.excluded("not selected by Auryn");
            }
        }
        return FilterResult.included("no id to select it by");
    }

    private static synchronized void list(String id) {
        String out = System.getProperty("auryn.out");
        if (out == null) {
            return;
        }
        try {
            if (listed == null) {
                new File(out).mkdirs();
                listed = new OutputStreamWriter(new FileOutputStream(
                        new File(out, UUID.randomUUID() + ".events")), StandardCharsets.UTF_8);
            }
            listed.write("L " + id + "\n");
            listed.flush();
        } catch (IOException e) {
            System.err.println("auryn: couldn't list a test: " + e);
        }
    }

    private static Set<String> load(String file) {
        if (file == null) {
            return null;
        }
        Set<String> ids = new HashSet<>();
        try {
            for (String line : Files.readAllLines(Paths.get(file), StandardCharsets.UTF_8)) {
                if (!line.trim().isEmpty()) {
                    ids.add(line.trim());
                }
            }
        } catch (IOException e) {
            throw new IllegalStateException("auryn: can't read " + file, e);
        }
        return ids;
    }
}
