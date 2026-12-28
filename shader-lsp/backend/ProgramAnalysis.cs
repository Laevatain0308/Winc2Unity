using System;
using System.Collections.Generic;
using System.Collections.Concurrent;
using System.Runtime.CompilerServices;
using System.Linq;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using ShaderLab.LanguageServer.Analysis;
using ShaderLab.Preprocessing;
using ShaderLab.Semantics;
using ShaderLab.Syntax.Hlsl;
using ShaderLab.Text;
using ShaderLab.Workspaces;

namespace ShaderLab.LanguageServer;

// These buffers are the original editor contents. The ordinary LSP document store
// contains projected text and cannot be reused across different callers of a header.
internal sealed class ProgramAnalysis
{
    private readonly DocumentStore sources = new();
    private readonly WorkspaceFileProvider provider;
    private const int Capacity = 2;
    private readonly List<Snapshot> cache = new(Capacity);
    private sealed record Snapshot(string Shader, int Line, string Identity,
        DependencySnapshot Dependencies, RoutedHlslEntry Entry);

    // Keep small answers after a model is evicted. A different query still needs
    // a model. Each answer owns a dependency read set, never the routed analysis.
    private sealed record Answer(string Key, DependencySnapshot Dependencies, ProgramHit[]? Hits);
    private readonly List<Answer> answers = new(32);

    // RPC dispatch is serial. Only this idle job runs off the dispatch thread.
    // A matching foreground request joins it; edits and other keys cancel first.
    private readonly object gate = new();
    private CancellationTokenSource? pending;
    private (string Shader, int Line, string Variant) warmKey;
    private readonly Timer trim;
    private long lastActivity;
    private int edits;
    private long lastCompact = -30000;

    public ProgramAnalysis()
    {
        provider = new WorkspaceFileProvider(sources);
        trim = new Timer(TrimIdle);
    }

    private void TrimIdle(object? state)
    {
        lock (gate)
        {
            long now = Environment.TickCount64;
            if (now - lastActivity < 1900)
            {
                trim.Change(2000, Timeout.Infinite);
                return;
            }
            // Preserve immediate undo during bursts, then release historic
            // routes. Answers never own a route and are dropped on edits.
            if (cache.Count > 1) cache.RemoveRange(0, cache.Count - 1);
            if (cache.Count == 1 && !sources.CaptureAll().Any(d =>
                Uri.TryCreate(d.Uri, UriKind.Absolute, out var uri) && uri.IsFile &&
                cache[0].Dependencies.Paths.Contains(uri.LocalPath, WorkspaceFileProvider.PathComparer)))
                cache.Clear();
            // Releasing the model alone leaves large committed segments in
            // the worker. Decommit only after sustained editing and idle,
            // at most once per 30 s. Never force GC on the request path.
            if (edits >= 8 && now - lastCompact >= 30000 &&
                GC.GetGCMemoryInfo().TotalCommittedBytes >= 128L * 1024 * 1024)
            {
                edits = 0;
                lastCompact = now;
                GC.Collect(GC.MaxGeneration, GCCollectionMode.Aggressive, true, true);
            }
        }

    }

    private static (string Shader, int Line, string Variant) Key(JsonElement q) =>
        (q.GetProperty("shader").GetString()!, q.GetProperty("line").GetInt32(),
            q.GetProperty("variant").GetRawText());

    private void CancelWarm()
    {
        pending?.Cancel();
        pending?.Dispose();
        pending = null;
    }

    public Task<JsonElement> Warm(JsonElement request, CancellationToken token)
    {
        CancelWarm();
        if (request.TryGetProperty("cancel", out _))
            return Task.FromResult(JsonSerializer.SerializeToElement(Array.Empty<ProgramHit>(), ProgramJson.Default.ProgramHitArray));
        var key = warmKey = Key(request);
        var payload = request.GetProperty("variant").Clone();
        pending = new CancellationTokenSource();
        var cancel = pending.Token;
        _ = WarmAfterDelay();
        async Task WarmAfterDelay()
        {
            try
            {
                await Task.Delay(120, cancel).ConfigureAwait(false);
                lock (gate)
                {
                    cancel.ThrowIfCancellationRequested();
                    if (Resolve(key.Shader, key.Line, EditorAnalysisVariant.Parse(payload), provider, false, new(), cancel) == null) return;
                    lastActivity = Environment.TickCount64;
                }
            }
            catch (OperationCanceledException) when (cancel.IsCancellationRequested) { }
            catch (Exception ex) { Console.Error.WriteLine("Shader warmup: " + ex.Message); }
        }
        return Task.FromResult(JsonSerializer.SerializeToElement(Array.Empty<ProgramHit>(), ProgramJson.Default.ProgramHitArray));
    }

    public Task<JsonElement> Update(JsonElement request, CancellationToken token)
    {
        CancelWarm();
        lock (gate) return UpdateCore(request);
    }

    private Task<JsonElement> UpdateCore(JsonElement request)
    {
        string uri = request.GetProperty("uri").GetString()!;
        string path = new Uri(uri).LocalPath;
        var previous = sources.Get(uri)?.Snapshot;
        var text = request.TryGetProperty("text", out var payload) ? payload.GetString() : null;
        if (previous?.Text != text)
        {
            if (previous != null)
            {
                sources.Close(uri);
                edits++;
                lastActivity = Environment.TickCount64;
                trim.Change(2000, Timeout.Infinite);
            }
            if (text != null)
            {
                sources.Open(uri, path.EndsWith(".shader", StringComparison.OrdinalIgnoreCase)
                    ? "shaderlab" : "hlsl", text, 1);
                if (previous != null)
                    GuardedPreprocessor.ReuseUnchangedSlices(previous, sources.Get(uri)!.Snapshot);
            }
            provider.RefreshOverlays();
            answers.RemoveAll(a => a.Dependencies.Paths.Contains(path, WorkspaceFileProvider.PathComparer));
            if (text == null)
                // Closed overlays fail IsCurrent, but may still donate unchanged
                // expanded regions to the disk rebuild or match a rapid reopen.
                cache.RemoveAll(c => WorkspaceFileProvider.PathComparer.Equals(c.Shader, path));
        }
        return Task.FromResult(JsonSerializer.SerializeToElement(Array.Empty<ProgramHit>(), ProgramJson.Default.ProgramHitArray));
    }

    // Ignore only complete trailing lines of whitespace and // comments. A line
    // splice or an open block comment could turn a seemingly inert edit into code.
    private static int CodeEnd(string text)
    {
        int end = text.Length;
        while (end > 0)
        {
            int last = text[end - 1] == '\n' ? end - 1 : end;
            int start = last == 0 ? 0 : text.LastIndexOf('\n', last - 1) + 1;
            var line = text.AsSpan(start, last - start);
            if (line.EndsWith("\r")) line = line[..^1];
            if (line.Contains('\r')) break;
            line = line.Trim();
            if (!line.IsEmpty && (!line.StartsWith("//") || line.Contains("*/", StringComparison.Ordinal)
                    || line.EndsWith("\\"))) break;
            end = start;
        }
        return end;
    }

    private static bool SameCode(TextSnapshot before, TextSnapshot after)
    {
        var a = before.Text.AsSpan(0, CodeEnd(before.Text)).TrimEnd();
        var b = after.Text.AsSpan(0, CodeEnd(after.Text)).TrimEnd();
        return !a.EndsWith("\\") && a.SequenceEqual(b);
    }

    // A single change in the width of spacing or blank lines between tokens
    // preserves the token stream. Translate queries and declaration spans in both
    // directions. Directives, literals, line splices and code changes must rebind.
    private sealed record Shift(int Boundary, int Delta, int Line, int Column, int LineDelta)
    {
        public static Shift? Between(TextSnapshot before, TextSnapshot after)
        {
            string a = before.Text, b = after.Text;
            int delta = b.Length - a.Length;
            if (delta == 0) return null;
            string shorter = delta < 0 ? b : a, longer = delta < 0 ? a : b;
            int i = shorter.AsSpan().CommonPrefixLength(longer);
            if (i == 0 || i == shorter.Length ||
                !shorter.AsSpan(i).SequenceEqual(longer.AsSpan(i+Math.Abs(delta)))) return null;
            var extra = longer.AsSpan(i, Math.Abs(delta));
            bool blankLines = shorter[i-1] == '\n' && !extra.ContainsAnyExcept('\n');
            if (blankLines)
            {
                if (shorter.Contains("__LINE__") || shorter.Contains("#line") ||
                    shorter.AsSpan(0, i).TrimEnd().EndsWith("\\")) return null;
            }
            else if (shorter[i-1] != ' ' || extra.ContainsAnyExcept(' ') ||
                !char.IsAsciiLetterOrDigit(shorter[i]) && shorter[i] != '_') return null;
            int start = shorter.LastIndexOf('\n', i-1) + 1;
            if (shorter.AsSpan(start, i-start).ContainsAny("#\"'\\/") ||
                shorter.AsSpan(0, start).TrimEnd().EndsWith("\\")) return null;
            int boundary = i + Math.Max(0,-delta);
            var pos = before.GetPosition(boundary);
            return new Shift(boundary, delta, pos.Line, pos.Character, blankLines ? delta : 0);
        }
        public int ToOriginal(int offset) => offset >= Boundary + Delta ? offset - Delta : offset;
        public ProgramHit Forward(ProgramHit hit) => LineDelta != 0 ? hit with {
            line = hit.line >= Line ? hit.line + LineDelta : hit.line,
            endLine = hit.endLine >= Line ? hit.endLine + LineDelta : hit.endLine
        } : hit with {
            column = hit.line == Line && hit.column >= Column ? hit.column + Delta : hit.column,
            endColumn = hit.endLine == Line && hit.endColumn >= Column ? hit.endColumn + Delta : hit.endColumn
        };
    }

    // Host syntax depends on the physical snapshot, never on a pass variant.
    private readonly ConditionalWeakTable<TextSnapshot, DocumentAnalysis> hosts = new();
    private DocumentAnalysis Host(WorkspaceFile file, CancellationToken token)
    {
        if (hosts.TryGetValue(file.Snapshot, out var host) && host.Document.Uri == file.Uri) return host;
        host = new DocumentAnalysis(file.AsSourceDocument("shaderlab"), token, hostOnly:true);
        hosts.AddOrUpdate(file.Snapshot, host);
        return host;
    }

    private Snapshot? Resolve(string shader, int line, EditorAnalysisVariant variant,
        WorkspaceFileProvider files, bool temporary, Dictionary<string, Shift> shifts, CancellationToken token)
    {
        // Validate disk reads as well as editor overlays. Never publish a
        // completion-only placeholder into the normal dependency graph.
        if (!temporary)
        {
            // A failed validation can still be an undo target. Try newest first.
            for (int index = cache.Count - 1; index >= 0; index--)
            {
                var found = cache[index];
                if (found.Shader != shader || found.Line != line || found.Identity != variant.Identity) continue;
                shifts.Clear();
                if (found.Dependencies.IsCurrent(token, (before, after) =>
                {
                    if (SameCode(before.Snapshot, after.Snapshot)) return true;
                    if (!WorkspaceFileProvider.PathComparer.Equals(before.Path, shader))
                    {
                        if (Shift.Between(before.Snapshot, after.Snapshot) is not { } shift) return false;
                        shifts[before.Uri] = shift;
                        return true;
                    }
                    // A sibling program changed. Match both the host span and every
                    // shared segment; line shifts and changed wrappers require rebinding.
                    var updated = Host(after, token);
                    return updated.EntryPlans.Any(p =>
                    {
                        if (!found.Entry.Span.Equals(p.Program.Span)) return false;
                        var segments = p.Segments.Select(s => HlslSource.FromEmbedded(updated.Source, s)).ToList();
                        return found.Entry.MatchesPlan(p.Program.Span, segments) && segments.All(s =>
                            before.Snapshot.GetPosition(s.ContentSpan.Start).Equals(after.Snapshot.GetPosition(s.ContentSpan.Start)));
                    });
                }))
                {
                    cache.RemoveAt(index);
                    cache.Add(found);
                    return found;
                }
            }
        }
        shifts.Clear();
        var dependencies = new DependencySnapshot(files);
        var file = dependencies.Read(shader, token);
        if (file == null) return null;
        var host = Host(file, token);
        var plan = host.EntryPlans.FirstOrDefault(p =>
            host.Source.GetPosition(p.Program.Span.Start).Line == line);
        if (plan == null) return null;
        var config = new IncludeConfiguration(Environment.CurrentDirectory, undefinedMacrosAreZero:true,
            analysisProfile:AnalysisProfile.D3D11, analysisVariant:variant);
        var segments = plan.Segments.Select(s => HlslSource.FromEmbedded(host.Source, s));
        var prior = cache.LastOrDefault(s => s.Shader == shader && s.Line == line);
        RoutedHlslEntry route;
        using (new RegionReuse(dependencies, prior?.Entry.Analysis, token))
        {
            route = new RoutedHlslEntry(plan.Program.Span, segments, host.Document.Uri, files,
                config, dependencies, host.Source, token);
        }
        token.ThrowIfCancellationRequested();
        var snapshot = new Snapshot(shader, line, variant.Identity, dependencies, route);
        if (!temporary)
        {
            if (cache.Count == Capacity) cache.RemoveAt(0);
            cache.Add(snapshot);
        }
        return snapshot;
    }

    public Task<JsonElement> Query(JsonElement q, CancellationToken token)
    {
        if (pending != null && warmKey != Key(q)) CancelWarm();
        lock (gate)
        {
            CancelWarm();
            try { return QueryCore(q, token); }
            finally { lastActivity = Environment.TickCount64; }
        }
    }

    private Task<JsonElement> QueryCore(JsonElement q, CancellationToken token)
    {
        var key = q.GetRawText();
        var index = answers.FindIndex(a => a.Key == key);
        if (index >= 0)
        {
            var answer = answers[index];
            answers.RemoveAt(index);
            if (answer.Dependencies.IsCurrent(token))
            {
                answers.Add(answer);
                return Task.FromResult(JsonSerializer.SerializeToElement(answer.Hits, ProgramJson.Default.ProgramHitArray));
            }
        }
        var shifts = new Dictionary<string, Shift>();
        var hits = Lookup(q, shifts, token, out var dependencies);
        if (hits != null && shifts.Count != 0)
        {
            for (int i = 0; i < hits.Length; i++)
                if (hits[i].uri is string uri && shifts.TryGetValue(uri, out var shift))
                    hits[i] = shift.Forward(hits[i]);
        }
        if (dependencies != null && shifts.Count == 0 && (hits?.Length ?? 0) <= 128 &&
            key.Length <= 8192)
        {
            if (answers.Count == 32) answers.RemoveAt(0);
            if (!answers.Any(a => a.Dependencies == dependencies) &&
                answers.Select(a => a.Dependencies).Distinct().Count() >= 8)
            {
                var oldest = answers[0].Dependencies;
                answers.RemoveAll(a => a.Dependencies == oldest);
            }
            answers.Add(new Answer(key, dependencies, hits));
        }
        return Task.FromResult(JsonSerializer.SerializeToElement(hits, ProgramJson.Default.ProgramHitArray));
    }

    // null delegates unsupported queries to ordinary language features.
    // An empty array is authoritative and must not be merged with unrelated programs.
    private ProgramHit[]? Lookup(JsonElement q, Dictionary<string, Shift> shifts, CancellationToken token,
        out DependencySnapshot? dependencies)
    {
        dependencies = null;
        string uri = q.GetProperty("uri").GetString()!;
        var input = sources.Get(uri);
        if (input == null) return null;
        var source = input.Snapshot;
        var pos = q.GetProperty("position");
        var offset = source.GetOffset(new TextPosition(pos.GetProperty("line").GetInt32(),
            pos.GetProperty("character").GetInt32()));
        string? op = q.GetProperty("op").GetString();
        var variant = EditorAnalysisVariant.Parse(q.GetProperty("variant"));
        var files = provider;
        int start = offset;
        bool Identifier(char c) => char.IsLetterOrDigit(c) || c == '_';
        while (start > 0 && Identifier(source.Text[start-1])) start--;
        bool member = start > 0 && source.Text[start-1] == '.';
        bool temporary = op == "complete" && member && start == offset &&
            (offset == source.Length || !Identifier(source.Text[offset]));
        if (op == "complete" && !member) return null;
        if (temporary)
        {
            var scratch = new DocumentStore();
            foreach (var doc in sources.CaptureAll())
                scratch.Open(doc.Uri, doc.LanguageId, doc.Uri == uri
                    ? source.Text.Insert(offset, "__winc_cursor") : doc.Snapshot.Text, 1);
            files = new WorkspaceFileProvider(scratch);
        }
        var snapshot = Resolve(q.GetProperty("shader").GetString()!, q.GetProperty("line").GetInt32(),
            variant, files, temporary, shifts, token);
        if (snapshot == null || snapshot.Entry.Analysis.Status != GuardedAnalysisStatus.Accepted) return null;
        if (!temporary && snapshot.Dependencies.Paths.Contains(new Uri(uri).LocalPath, WorkspaceFileProvider.PathComparer))
            dependencies = snapshot.Dependencies;
        var route = snapshot.Entry;
        var prefix = op == "complete" ? source.Text.Substring(start, offset-start) : "";
        if (shifts.TryGetValue(uri, out var edit))
        {
            offset = edit.ToOriginal(offset);
            start = edit.ToOriginal(start);
        }
        var analysis = route.Analysis;
        if (op == "entry")
        {
            string? name = q.GetProperty("entry").GetString();
            return analysis.Declarations.Where(d => d.Symbol.Name == name && d.Symbol.FunctionSignature != null)
                .Select(d => Target(d.Composition, d.Symbol)).OfType<ProgramHit>().Distinct().ToArray();
        }
        if (op == "complete")
        {
            var result = GuardedLookup.CompleteMembers(analysis, route.Conditions, uri, offset,
                prefix, token);
            if (result.Status != GuardedQueryStatus.Resolved || result.Truncated) return null;
            return result.Candidates.Select(c => new ProgramHit(c.Symbol.Name, c.Symbol.Type.Name))
                .DistinctBy(h => h.name).ToArray();
        }
        if (start < offset) offset = start;
        var query = GuardedLookup.Query(analysis,route.Conditions,uri,offset,token);
        if (member && query.Status == GuardedQueryStatus.NoBinding && !query.Truncated)
            return Array.Empty<ProgramHit>();
        if (query.Status != GuardedQueryStatus.Resolved || query.Truncated) return null;
        var mapped = query.Candidates.Select(c => Target(c.Composition,c.Symbol))
            .OfType<ProgramHit>().Distinct().ToArray();
        return mapped.Length == 0 ? null : mapped;
    }

    private static ProgramHit? Target(ComposedHlsl composition,HlslSymbol symbol)
    {
        if (composition.Original(symbol.Declaration) is not { } origin) return null;
        var start = origin.Source.GetPosition(origin.Span.Start);
        var end = origin.Source.GetPosition(origin.Span.End);
        return new ProgramHit(symbol.Name,symbol.Type.Name,origin.Uri,start.Line,start.Character,end.Line,end.Character);
    }
}

internal sealed record ProgramHit(string name, string type, string? uri=null,
    int line=0,int column=0,int endLine=0,int endColumn=0);
[JsonSerializable(typeof(ProgramHit[]))]
internal partial class ProgramJson : JsonSerializerContext { }

// One transfer table per in-progress build. Parallel region workers consume an
// old result at most once, preserving distinct symbol identities for duplicates.
// Neither the answer cache nor a completed model retains the transfer table.
internal sealed class RegionReuse : IDisposable
{
    private static readonly ConditionalWeakTable<DependencySnapshot, RegionReuse> builds = new();
    private readonly DependencySnapshot files;
    private readonly ConcurrentDictionary<string, HlslSemanticResult> reusable = new(StringComparer.Ordinal);

    public RegionReuse(DependencySnapshot files, GuardedDeclarations? previous, CancellationToken token)
    {
        this.files = files;
        if (previous?.Status != GuardedAnalysisStatus.Accepted) return;
        foreach (var region in previous.Regions.Select(r => r.Composition)
            .Concat(previous.Members.Select(m => m.Composition))
            .Concat(previous.Declarations.Select(d => d.Composition)))
        {
            token.ThrowIfCancellationRequested();
            var result = region.Semantics;
            reusable.TryAdd(result.Parse.Lex.Source.Document.Text, result);
        }
        builds.Add(files, this);
    }

    public static bool TryTake(DependencySnapshot files, string text, out HlslSemanticResult result)
    {
        result = null!;
        return builds.TryGetValue(files, out var build) && build.reusable.TryRemove(text, out result!);
    }

    public void Dispose() => builds.Remove(files);
}
