// One synchronous request per line. Use the exact libraries shipped with the S1 worker.
using System.Diagnostics;
using System.Text.Json;
using ShaderLab.LanguageServer.Analysis;
using ShaderLab.Syntax.Hlsl;
using ShaderLab.Workspaces;
using ShaderLab.Preprocessing;

if (args[0] == "--frame") { foreach (var path in args.Skip(1)) FrameProbe.Test(path); return; }
var files = new DocumentStore();
var provider = new WorkspaceFileProvider(files);
var root = args[0];
DocumentAnalysis? host = null;
ComposedHlsl? model = null;
RoutedHlslEntry? route = null;
int version = 0;
object Query(JsonElement q)
{
    string Str(string key) => q.TryGetProperty(key, out var x) ? x.GetString()! : "";
    var uri = Str("uri");
    if (q.TryGetProperty("text", out var text))
    {
        bool shader = uri.EndsWith(".shader");
        if (files.Get(uri) != null) files.Close(uri);
        files.Open(uri, shader ? "shaderlab" : "hlsl", text.GetString()!, ++version);
        model = null; route = null;
        if (shader) host = new DocumentAnalysis(files.Get(uri)!);
    }
    if (host == null) return new { };
    if (q.TryGetProperty("program", out var pos))
    {
        model = null; route = null;
        var plan = host.EntryPlans.SingleOrDefault(p => p.Program.Span.Start <= pos.GetInt32()
            && pos.GetInt32() < p.Program.Span.End);
        if (plan == null) return new { error = "no program", count = host.EntryPlans.Count };
        var variant = EditorAnalysisVariant.Parse(q.GetProperty("variant"));
        var config = new IncludeConfiguration(root, undefinedMacrosAreZero: true,
            analysisProfile: AnalysisProfile.D3D11, analysisVariant: variant);
        var segments = plan.Segments.Select(s => HlslSource.FromEmbedded(host.Source, s));
        if (q.TryGetProperty("guarded", out _))
        {
            route = new RoutedHlslEntry(plan.Program.Span, segments, host.Document.Uri, provider,
                config, new DependencySnapshot(provider), host.Source, default);
        }
        else
        {
            var pre = PreprocessedEntry.Build(segments, host.Document.Uri, provider, config);
            if (pre.Candidates.Count != 1 || pre.Limitations.Count > 0)
                return new
                {
                    error = "preprocess",
                    count = pre.Candidates.Count,
                    pre.Limitations,
                    suspects = pre.Dependencies.Paths.Select(p => pre.Dependencies.Captured(p))
                        .Where(f => f != null).SelectMany(f => f!.Snapshot.Text.Split('\n')
                            .Where(l => System.Text.RegularExpressions.Regex.IsMatch(l, @"^\s*#\s*ifn?def\s+\w+\s*\S+") && l.Contains("//"))
                            .Select(l => Path.GetFileName(f.Path) + ":" + l.Trim())).Take(5)
                };
            model = ComposedHlsl.Create(pre.Candidates.Single(), pre.Dependencies, host.Document.Uri, host.Source, default);
        }
    }
    if (route != null)
    {
        var a = route.Analysis;
        var targets = a.Declarations.Where(d => d.Symbol.Name == Str("entry") &&
            d.Symbol.FunctionSignature != null).Select(d => d.Composition.Original(d.Symbol.Declaration));
        var query = "declarations";
        string? problem = null;
        if (q.TryGetProperty("offset", out var at))
        {
            var g = GuardedLookup.Query(a, route.Conditions, uri, at.GetInt32());
            targets = g.Candidates.Select(c => c.Composition.Original(c.Symbol.Declaration));
            query = g.Status.ToString();
            problem = g.Limitation;
        }
        var mappedHits = targets.Select(loc => new
        {
            uri = loc?.Uri,
            line = loc?.Source.GetPosition(loc.Value.Span.Start).Line,
            col = loc?.Source.GetPosition(loc.Value.Span.Start).Character
        }).ToArray();
        var completion = q.TryGetProperty("complete", out var point)
            ? GuardedLookup.CompleteMembers(a, route.Conditions, uri, point.GetInt32(), Str("prefix")) : null;
        return new
        {
            status = a.Status.ToString(),
            query,
            hits = mappedHits,
            problem,
            a.Limitations,
            pp = route.Preprocessing.Limitations,
            symbols = a.Declarations.Count,
            names = q.TryGetProperty("inspect", out _) ? a.Declarations.Select(d => d.Symbol.Name).ToArray() : null,
            fields = completion?.Candidates.Select(c => c.Symbol.Name).ToArray(),
            completion = completion?.Status.ToString()
        };
    }
    if (model == null) return new { plans = host.EntryPlans.Count };
    var sem = model.Semantics;
    var candidates = sem.Symbols.Where(s => s.Name == Str("entry") && s.FunctionSignature != null);
    if (q.TryGetProperty("offset", out var offset))
    {
        var offsets = model.Offsets(uri, offset.GetInt32()).ToHashSet();
        candidates = sem.Bindings.Where(b => offsets.Contains(b.Span.Start))
            .SelectMany(b => b.Candidates).DistinctBy(s => s.Id);
    }
    var hits = candidates.Select(s =>
    {
        var loc = model.Original(s.Declaration);
        return new
        {
            s.Name,
            uri = loc?.Uri,
            line = loc?.Source.GetPosition(loc.Value.Span.Start).Line,
            col = loc?.Source.GetPosition(loc.Value.Span.Start).Character
        };
    }).ToArray();
    var fields = sem.Symbols.Where(s => s.Name == Str("structure") && s.Members != null)
        .SelectMany(s => s.Members!.Symbols).Select(s => s.Name).ToArray();
    return new { hits, fields, names = q.TryGetProperty("inspect", out _) ? sem.Symbols.Select(s => s.Name).ToArray() : null, symbols = sem.Symbols.Count, plans = host.EntryPlans.Count };
}
while (Console.ReadLine() is string line)
{
    using var input = JsonDocument.Parse(line);
    var before = GC.GetAllocatedBytesForCurrentThread();
    var start = Stopwatch.GetTimestamp();
    object result;
    try { result = Query(input.RootElement); }
    catch (Exception e) { result = new { error = e.Message, type = e.GetType().Name }; }
    var ms = Stopwatch.GetElapsedTime(start).TotalMilliseconds;
    var bytes = GC.GetAllocatedBytesForCurrentThread() - before;
    Console.WriteLine(JsonSerializer.Serialize(new { result, ms, bytes }));
}
