package auryn.junit;

import java.lang.instrument.ClassFileTransformer;
import java.security.ProtectionDomain;

import org.jacoco.agent.rt.internal_0d33b58.asm.ClassReader;
import org.jacoco.agent.rt.internal_0d33b58.asm.ClassVisitor;
import org.jacoco.agent.rt.internal_0d33b58.asm.ClassWriter;
import org.jacoco.agent.rt.internal_0d33b58.asm.Label;
import org.jacoco.agent.rt.internal_0d33b58.asm.MethodVisitor;
import org.jacoco.agent.rt.internal_0d33b58.asm.Opcodes;

/**
 * Wraps every method body of the project's classes in a handler that records the method and
 * rethrows: `try { body } catch (Throwable t) { Rec.passed("Class.methodDesc"); throw t; }`.
 *
 * JaCoCo marks code run by probes at the end of each straight run of code, so a run an exception
 * leaves halfway counts as not run: a method that only passes an exception on (it calls the code
 * that throws, and the test expects the exception) shows as never entered, and a change to it
 * would not select that test. The handler records exactly those exits. Asm is JaCoCo's own copy,
 * relocated inside its agent jar (always loaded with this one, pinned to the same version), so the
 * project's asm is never touched. Constructors are left alone: no handler may cover the code
 * before their `super(...)` call.
 */
final class Wrap implements ClassFileTransformer {
    private final String[] prefixes;

    /** `includes`: JaCoCo's syntax, `org.ex.*:com.acme.*`: the project's own packages. */
    Wrap(String includes) {
        String[] parts = includes == null || includes.isEmpty() ? new String[0] : includes.split(":");
        prefixes = new String[parts.length];
        for (int i = 0; i < parts.length; i++) {
            String p = parts[i].replace('.', '/');
            int star = p.indexOf('*');
            prefixes[i] = star >= 0 ? p.substring(0, star) : p;
        }
    }

    @Override
    public byte[] transform(ClassLoader loader, String name, Class<?> redefined, ProtectionDomain pd, byte[] bytes) {
        if (name == null || redefined != null || !included(name)) {
            return null;
        }
        try {
            ClassReader r = new ClassReader(bytes);
            ClassWriter w = new ClassWriter(r, 0);
            r.accept(new Cv(w, name), 0);
            return w.toByteArray();
        } catch (Throwable t) {  // a method grown past 64 KB, a class asm can't read: left as it is
            return null;
        }
    }

    private boolean included(String name) {
        for (String p : prefixes) {
            if (name.startsWith(p)) {
                return true;
            }
        }
        return false;
    }

    private static final class Cv extends ClassVisitor {
        private final String owner;
        private int version;

        Cv(ClassVisitor cv, String owner) {
            super(Opcodes.ASM9, cv);
            this.owner = owner;
        }

        @Override
        public void visit(int version, int access, String name, String sig, String sup, String[] ifaces) {
            this.version = version & 0xFFFF;
            super.visit(version, access, name, sig, sup, ifaces);
        }

        @Override
        public MethodVisitor visitMethod(int access, String name, String desc, String sig, String[] exc) {
            MethodVisitor mv = super.visitMethod(access, name, desc, sig, exc);
            if (mv == null || (access & (Opcodes.ACC_ABSTRACT | Opcodes.ACC_NATIVE)) != 0
                    || name.equals("<init>") || name.equals("$jacocoInit")) {
                return mv;
            }
            return new Mv(mv, owner + "." + name + desc, version >= 50);
        }
    }

    private static final class Mv extends MethodVisitor {
        private final String id;
        private final boolean frames;
        private final Label start = new Label();

        Mv(MethodVisitor mv, String id, boolean frames) {
            super(Opcodes.ASM9, mv);
            this.id = id;
            this.frames = frames;
        }

        @Override
        public void visitCode() {
            super.visitCode();
            super.visitLabel(start);
        }

        @Override
        public void visitMaxs(int maxStack, int maxLocals) {
            Label end = new Label();
            super.visitLabel(end);
            if (frames) {  // the handler keeps no locals: valid whatever the body held in them
                super.visitFrame(Opcodes.F_FULL, 0, new Object[0], 1, new Object[] {"java/lang/Throwable"});
            }
            super.visitLdcInsn(id);
            super.visitMethodInsn(Opcodes.INVOKESTATIC, "auryn/junit/Rec", "passed", "(Ljava/lang/String;)V", false);
            super.visitInsn(Opcodes.ATHROW);
            // last in the exception table: the body's own handlers come first
            super.visitTryCatchBlock(start, end, end, null);
            super.visitMaxs(Math.max(maxStack, 2), maxLocals);
        }
    }
}
