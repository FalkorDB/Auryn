"""Namespace knowledge for qualifying an EXTERNAL receiver type in the tree-sitter pass.

The fast pass names an unresolved callee by its receiver's type (ADR 0004 placeholder,
`extern://csharp/<Type>.<Method>`). The Roslyn deep pass names the same callee fully qualified
(`System.Net.Http.HttpClient.GetAsync`), and a real definition in another repo carries that
fully-qualified linkage key too -- so a bare `HttpClient.GetAsync` converges with neither.
Without a symbol table the only way to recover the namespace is to know where well-known types
live and check that namespace is actually visible to the file (a `using`, a `global using`, or
an SDK implicit using). This table is that knowledge: deliberately limited to the types code
most often calls through, never guessed for anything else (an uncatalogued type stays bare).

A name living in several namespaces lists them all; the file's usings must make exactly one
visible, otherwise the name is left bare rather than guessed (see resolution._qualify_type).
"""

from __future__ import annotations

# The SDK's implicit global usings (`<ImplicitUsings>enable</ImplicitUsings>`, Microsoft.NET.Sdk):
# visible to every file of a modern project with no `using` line at all. Only the base SDK set --
# the Web SDK's extra Microsoft.* ones are NOT assumed, since a non-web project may have a
# same-named type of its own (e.g. a Serilog/NLog `ILogger`).
IMPLICIT_USINGS = frozenset({
    "System",
    "System.Collections.Generic",
    "System.IO",
    "System.Linq",
    "System.Net.Http",
    "System.Threading",
    "System.Threading.Tasks",
})

# C# keyword type -> its System type: `string s; s.Trim()` is `System.String.Trim` to Roslyn.
KEYWORD_TYPES = {
    "string": "System.String", "object": "System.Object", "bool": "System.Boolean",
    "byte": "System.Byte", "sbyte": "System.SByte", "char": "System.Char", "decimal": "System.Decimal",
    "double": "System.Double", "float": "System.Single", "int": "System.Int32", "uint": "System.UInt32",
    "long": "System.Int64", "ulong": "System.UInt64", "short": "System.Int16", "ushort": "System.UInt16",
    "nint": "System.IntPtr", "nuint": "System.UIntPtr",
}

_BY_NAMESPACE: dict[str, tuple[str, ...]] = {
    "System": (
        "Action", "Activator", "AppContext", "AppDomain", "ArgumentException", "ArgumentNullException",
        "ArgumentOutOfRangeException", "Array", "BitConverter", "Boolean", "Buffer", "Byte", "Char", "Console",
        "Convert", "DateOnly", "DateTime", "DateTimeOffset", "Decimal", "Delegate", "Double", "Enum",
        "Environment", "EventHandler", "Exception", "Func", "GC", "Guid", "IAsyncDisposable", "IDisposable",
        "IServiceProvider", "Int16", "Int32", "Int64", "InvalidOperationException", "Lazy", "Math", "MathF",
        "Memory", "NotImplementedException", "NotSupportedException", "Nullable", "Object", "OperatingSystem",
        "Random", "ReadOnlyMemory", "ReadOnlySpan", "Span", "String", "StringComparer", "TimeOnly", "TimeSpan",
        "TimeZoneInfo", "Tuple", "Type", "Uri", "UriBuilder", "ValueTuple", "Version", "WeakReference",
    ),
    "System.Collections.Generic": (
        "Comparer", "Dictionary", "EqualityComparer", "HashSet", "IAsyncEnumerable", "IAsyncEnumerator",
        "ICollection", "IComparer", "IDictionary", "IEnumerable", "IEnumerator", "IEqualityComparer", "IList",
        "IReadOnlyCollection", "IReadOnlyDictionary", "IReadOnlyList", "ISet", "KeyValuePair", "LinkedList",
        "List", "PriorityQueue", "Queue", "SortedDictionary", "SortedList", "SortedSet", "Stack",
    ),
    "System.Collections.Concurrent": (
        "BlockingCollection", "ConcurrentBag", "ConcurrentDictionary", "ConcurrentQueue", "ConcurrentStack",
    ),
    "System.Collections.Immutable": ("ImmutableArray", "ImmutableDictionary", "ImmutableHashSet", "ImmutableList"),
    "System.IO": (
        "BinaryReader", "BinaryWriter", "BufferedStream", "Directory", "DirectoryInfo", "DriveInfo", "File",
        "FileInfo", "FileStream", "FileSystemWatcher", "MemoryStream", "Path", "Stream", "StreamReader",
        "StreamWriter", "StringReader", "StringWriter", "TextReader", "TextWriter",
    ),
    "System.Linq": ("Enumerable", "IGrouping", "ILookup", "IOrderedEnumerable", "IOrderedQueryable", "IQueryable", "Queryable"),
    "System.Net": (
        "Cookie", "CookieContainer", "Dns", "HttpListener", "HttpWebRequest", "IPAddress", "NetworkCredential",
        "WebClient", "WebRequest", "WebUtility",
    ),
    "System.Net.Http": (
        "ByteArrayContent", "DelegatingHandler", "FormUrlEncodedContent", "HttpClient", "HttpClientHandler",
        "HttpContent", "HttpMessageHandler", "HttpMethod", "HttpRequestMessage", "HttpResponseMessage",
        "IHttpClientFactory", "MultipartFormDataContent", "SocketsHttpHandler", "StreamContent", "StringContent",
    ),
    "System.Threading": (
        "AsyncLocal", "AutoResetEvent", "Barrier", "CancellationToken", "CancellationTokenSource",
        "CountdownEvent", "Interlocked", "ManualResetEvent", "ManualResetEventSlim", "Monitor", "Mutex",
        "ReaderWriterLockSlim", "Semaphore", "SemaphoreSlim", "SpinLock", "SpinWait", "Thread", "ThreadLocal",
        "ThreadPool", "Timer", "Volatile",
    ),
    "System.Threading.Tasks": ("Parallel", "Task", "TaskCompletionSource", "TaskFactory", "TaskScheduler", "ValueTask"),
    "System.Threading.Channels": ("Channel", "ChannelReader", "ChannelWriter"),
    "System.Timers": ("Timer",),
    "System.Text": ("Encoding", "StringBuilder", "UTF8Encoding"),
    "System.Text.RegularExpressions": ("Group", "Match", "MatchCollection", "Regex"),
    "System.Text.Json": ("JsonDocument", "JsonElement", "JsonSerializer", "JsonSerializerOptions", "Utf8JsonReader", "Utf8JsonWriter"),
    "System.Text.Json.Nodes": ("JsonArray", "JsonNode", "JsonObject"),
    "System.Diagnostics": (
        "Activity", "ActivitySource", "Debug", "Debugger", "EventLog", "Process", "ProcessStartInfo",
        "StackTrace", "Stopwatch", "Trace",
    ),
    "System.Reflection": ("Assembly", "ConstructorInfo", "FieldInfo", "MemberInfo", "MethodInfo", "ParameterInfo", "PropertyInfo"),
    "System.Globalization": ("CultureInfo",),
    "System.Security.Claims": ("Claim", "ClaimsIdentity", "ClaimsPrincipal"),
    "System.Security.Cryptography": ("Aes", "HMACSHA256", "MD5", "RSA", "RandomNumberGenerator", "Rfc2898DeriveBytes", "SHA1", "SHA256"),
    "System.Xml": ("XmlDocument", "XmlElement", "XmlNode", "XmlReader", "XmlWriter"),
    "System.Xml.Linq": ("XAttribute", "XDocument", "XElement"),
    "System.Xml.Serialization": ("XmlSerializer",),
    "System.Data": ("DataColumn", "DataRow", "DataSet", "DataTable", "IDataReader", "IDbCommand", "IDbConnection"),
    "System.Data.Common": ("DbCommand", "DbConnection", "DbDataReader"),
    "System.Data.SqlClient": ("SqlCommand", "SqlConnection", "SqlDataReader", "SqlParameter"),
    "Microsoft.Data.SqlClient": ("SqlCommand", "SqlConnection", "SqlDataReader", "SqlParameter"),
    "Microsoft.Extensions.Logging": ("ILogger", "ILoggerFactory", "LoggerFactory"),
    "Microsoft.Extensions.Configuration": ("ConfigurationBuilder", "IConfiguration", "IConfigurationRoot", "IConfigurationSection"),
    "Microsoft.Extensions.DependencyInjection": (
        "ActivatorUtilities", "IServiceCollection", "IServiceScope", "IServiceScopeFactory", "ServiceCollection",
        "ServiceProvider",
    ),
    "Microsoft.Extensions.Options": ("IOptions", "IOptionsMonitor", "IOptionsSnapshot", "Options"),
    "Microsoft.Extensions.Caching.Memory": ("IMemoryCache", "MemoryCache"),
    "Microsoft.Extensions.Caching.Distributed": ("IDistributedCache",),
    "Microsoft.Extensions.Hosting": (
        "BackgroundService", "Host", "IHost", "IHostApplicationLifetime", "IHostBuilder", "IHostEnvironment",
        "IHostedService",
    ),
    "Microsoft.AspNetCore.Builder": ("IApplicationBuilder", "WebApplication", "WebApplicationBuilder"),
    "Microsoft.AspNetCore.Http": ("HttpContext", "HttpRequest", "HttpResponse", "IFormFile", "IHttpContextAccessor", "Results"),
    "Microsoft.AspNetCore.Identity": ("RoleManager", "SignInManager", "UserManager"),
    "Microsoft.EntityFrameworkCore": ("DbContext", "DbContextOptionsBuilder", "DbSet", "EF", "ModelBuilder"),
    "Newtonsoft.Json": ("JsonConvert", "JsonSerializer", "JsonSerializerSettings"),
    "Newtonsoft.Json.Linq": ("JArray", "JObject", "JToken"),
    # Serilog/NLog also declare an `ILogger`: listing them makes a file importing one of them AND
    # Microsoft.Extensions.Logging ambiguous (left bare) instead of silently picking one.
    "Serilog": ("ILogger", "Log"),
    "NLog": ("ILogger", "LogManager", "Logger"),
}

TYPE_NAMESPACES: dict[str, tuple[str, ...]] = {}
for _ns, _names in _BY_NAMESPACE.items():
    for _name in _names:
        TYPE_NAMESPACES[_name] = (*TYPE_NAMESPACES.get(_name, ()), _ns)
del _ns, _names, _name

# Instance/extension method names the BCL (object, collections, LINQ, string, Task, streams, ...)
# exposes on the types an UNTYPED receiver most often holds. For such a receiver (`var x = Make();
# x.Add(y)`) a project method of the same name is only one of (at least) two possible targets, so
# the fast pass leaves the call unresolved instead of binding it to the project method -- the C#
# analogue of the Rust fast pass's std-method table (#919). Names absent here (`AddItem`,
# `UpdateBrand`) are left to the arity rule (resolution._unknown_receiver_target).
COMMON_METHOD_NAMES = frozenset({
    # object
    "Equals", "GetHashCode", "GetType", "ToString", "CompareTo", "Clone",
    # collections / dictionaries / sets / queues
    "Add", "AddRange", "Clear", "Contains", "ContainsKey", "ContainsValue", "CopyTo", "Dequeue", "Enqueue",
    "Exists", "Find", "FindAll", "FindIndex", "ForEach", "GetEnumerator", "GetOrAdd", "GetValueOrDefault",
    "IndexOf", "Insert", "InsertRange", "LastIndexOf", "MoveNext", "Peek", "Pop", "Push", "Remove", "RemoveAll",
    "RemoveAt", "RemoveRange", "Reset", "Reverse", "Sort", "ToArray", "TryAdd", "TryDequeue", "TryGetValue",
    "TryPeek", "TryPop", "TryRemove", "TryUpdate", "UnionWith", "IntersectWith", "ExceptWith", "AddOrUpdate",
    # LINQ (incl. EF Core's async/Include)
    "Aggregate", "All", "Any", "AnyAsync", "AsEnumerable", "AsNoTracking", "AsQueryable", "Average", "Cast",
    "Concat", "Count", "CountAsync", "DefaultIfEmpty", "Distinct", "ElementAt", "Except", "First",
    "FirstOrDefault", "FirstOrDefaultAsync", "FirstAsync", "GroupBy", "GroupJoin", "Include", "Intersect", "Join",
    "Last", "LastOrDefault", "LongCount", "Max", "Min", "OfType", "OrderBy", "OrderByDescending", "Select",
    "SelectMany", "SequenceEqual", "Single", "SingleOrDefault", "SingleOrDefaultAsync", "Skip", "SkipWhile",
    "Sum", "Take", "TakeWhile", "ThenBy", "ThenByDescending", "ThenInclude", "ToDictionary", "ToHashSet",
    "ToList", "ToListAsync", "ToArrayAsync", "ToLookup", "Union", "Where", "Zip",
    # string / StringBuilder
    "Append", "AppendFormat", "AppendLine", "EndsWith", "Format", "IsMatch", "Normalize", "PadLeft", "PadRight",
    "Replace", "Split", "StartsWith", "Substring", "ToLower", "ToLowerInvariant", "ToUpper", "ToUpperInvariant",
    "Trim", "TrimEnd", "TrimStart",
    # Task / delegates / async
    "BeginInvoke", "ConfigureAwait", "ContinueWith", "DynamicInvoke", "EndInvoke", "GetAwaiter", "GetResult",
    "Invoke", "Wait", "WaitAsync",
    # HttpClient (incl. System.Net.Http.Json's extensions) -- an untyped `client` is as likely an HttpClient
    "DeleteAsync", "DeleteFromJsonAsync", "GetAsync", "GetByteArrayAsync", "GetFromJsonAsync", "GetStreamAsync",
    "GetStringAsync", "PatchAsJsonAsync", "PatchAsync", "PostAsJsonAsync", "PostAsync", "PutAsJsonAsync", "PutAsync",
    "SendAsync",
    # IDisposable / streams / readers / writers
    "Close", "CopyToAsync", "Dispose", "DisposeAsync", "Flush", "FlushAsync", "Read", "ReadAsync", "ReadLine",
    "ReadLineAsync", "ReadToEnd", "ReadToEndAsync", "Seek", "Write", "WriteAsync", "WriteLine", "WriteLineAsync",
    # misc value types / enums / lazy / cancellation / sync
    "Cancel", "HasFlag", "Release", "Set", "ThrowIfCancellationRequested",
})

# STATIC-only BCL method names (`int.Parse(s)`, `Guid.TryParse(s, out g)`). They guard only a
# receiver that may BE a type name (an undeclared capitalized identifier, a keyword type): an
# instance receiver -- a local, a parameter, a field -- can't call a static method, so for it a
# unique project `Parse` still binds.
COMMON_STATIC_METHOD_NAMES = frozenset({"Parse", "TryParse"})

# Value types (structs) among the catalogued and keyword types: `int? x` / `DateTime? d` is a
# `System.Nullable<T>`, so a call on it (`x.GetValueOrDefault()`) is a `System.Nullable` member to
# Roslyn -- unlike `string? s`, a nullable REFERENCE annotation that leaves the type `System.String`.
VALUE_TYPES = frozenset({
    *(k for k in KEYWORD_TYPES if k not in ("string", "object")),
    "Boolean", "Byte", "CancellationToken", "Char", "DateOnly", "DateTime", "DateTimeOffset", "Decimal", "Double",
    "Guid", "ImmutableArray", "Int16", "Int32", "Int64", "JsonElement", "KeyValuePair", "Memory", "ReadOnlyMemory",
    "ReadOnlySpan", "Span", "SpinLock", "TimeOnly", "TimeSpan", "ValueTask", "ValueTuple",
})
