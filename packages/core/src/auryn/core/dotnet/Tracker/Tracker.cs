// Auryn's .NET coverage tracker. The instrumenter (../Instrument) puts a call to Probe.Hit(id) at the
// start of every method of the project's assemblies; this assembly counts nothing, it only notes
// which methods ran. It loads as a startup hook (DOTNET_STARTUP_HOOKS), before the test
// application's Main, so the instrumented assemblies bind to it by name, whatever their deps.json
// says. When the process exits it writes the ids that ran to a file of its own under
// AURYN_DOTNET_HITS: a child process the tests start, inheriting the variables, writes its own.

using System;
using System.IO;
using System.Threading;

namespace Auryn.Coverage
{
    public static class Probe
    {
        private static byte[] s_hits = new byte[Size()];
        private static int s_written;

        private static int Size()
        {
            int n;
            string v = Environment.GetEnvironmentVariable("AURYN_DOTNET_PROBES");
            return v != null && int.TryParse(v, out n) && n > 0 ? n : 1 << 22;
        }

        public static void Hit(int id)
        {
            byte[] hits = s_hits;
            if ((uint)id < (uint)hits.Length)
            {
                hits[id] = 1;
            }
        }

        internal static void Start()
        {
            AppDomain.CurrentDomain.ProcessExit += (s, e) => Write();
            AppDomain.CurrentDomain.DomainUnload += (s, e) => Write();
        }

        private static void Write()
        {
            string dir = Environment.GetEnvironmentVariable("AURYN_DOTNET_HITS");
            if (string.IsNullOrEmpty(dir) || Interlocked.Exchange(ref s_written, 1) != 0)
            {
                return;
            }
            byte[] hits = s_hits;
            string name = Path.Combine(dir, System.Diagnostics.Process.GetCurrentProcess().Id + "-" + Guid.NewGuid().ToString("N"));
            using (var w = new BinaryWriter(File.Create(name + ".tmp")))
            {
                for (int i = 0; i < hits.Length; i++)
                {
                    if (hits[i] != 0)
                    {
                        w.Write(i);
                    }
                }
            }
            File.Move(name + ".tmp", name + ".hits");  // complete or absent
        }
    }
}

// The runtime calls StartupHook.Initialize() before Main: a class of this name in no namespace.
internal class StartupHook
{
    public static void Initialize()
    {
        Auryn.Coverage.Probe.Start();
    }
}
