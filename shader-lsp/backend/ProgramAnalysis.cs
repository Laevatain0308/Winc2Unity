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
internal sealed partial class ProgramAnalysis
{
    private readonly DocumentStore sources = new();
    private readonly WorkspaceFileProvider provider;
    private const int Capacity = 2;
    // Only names, never a reference to a closed overlay or its semantic model.
    private readonly HashSet<string> closedTypes = new(StringComparer.Ordinal);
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
                cache[0].Dependencies.ContainsPath(uri.LocalPath)))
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
            answers.RemoveAll(a => a.Dependencies.ContainsPath(path));
            closedTypes.Clear();
            if (text == null)
            {
                foreach (var model in cache)
                foreach (var d in model.Entry.Analysis.Declarations)
                    if (closedTypes.Count < 512 && d.Symbol.Kind == HlslSymbolKind.Structure &&
                        d.Composition.Original(d.Symbol.Declaration)?.Uri == uri &&
                        previous?.Text.Contains(d.Symbol.Name, StringComparison.Ordinal) == true)
                        closedTypes.Add(d.Symbol.Name);
                // Closed overlays fail IsCurrent, but may still donate unchanged
                // expanded regions to the disk rebuild or match a rapid reopen.
                cache.RemoveAll(c => WorkspaceFileProvider.PathComparer.Equals(c.Shader, path));
            }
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
        (Snapshot Model, WorkspaceFile Before, WorkspaceFile After)? body = null;
        if (!temporary)
        {
            // A failed validation can still be an undo target. Try newest first.
            for (int index = cache.Count - 1; index >= 0; index--)
            {
                var found = cache[index];
                if (found.Shader != shader || found.Line != line || found.Identity != variant.Identity) continue;
                shifts.Clear();
                WorkspaceFile? edited = null, current = null;
                if (found.Dependencies.IsCurrent(token, (before, after) =>
                {
                    if (SameCode(before.Snapshot, after.Snapshot)) return true;
                    if (!WorkspaceFileProvider.PathComparer.Equals(before.Path, shader))
                    {
                        if (Shift.Between(before.Snapshot, after.Snapshot) is not { } shift)
                        {
                            if (edited != null || body != null || !before.Path.EndsWith(".hlsl", StringComparison.OrdinalIgnoreCase))
                                return false;
                            edited = before;
                            current = after;
                            return true;
                        }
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
                    if (edited != null)
                    {
                        if (shifts.Count == 0) body = (found, edited, current!);
                        continue;
                    }
                    cache.RemoveAt(index);
                    cache.Add(found);
                    return found;
                }
            }
        }
        shifts.Clear();
        if (body is { } change &&
            change.Model.Dependencies.WithOverlay(change.Before, change.After) is { } fork &&
            change.Model.Entry.EditFunction(change.Before, change.After, fork, token) is { } rebound)
        {
            token.ThrowIfCancellationRequested();
            var patched = new Snapshot(shader, line, variant.Identity, fork, rebound);
            if (cache.Count == Capacity) cache.RemoveAt(0);
            cache.Add(patched);
            return patched;
        }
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
                config, dependencies, host.Source, token, navigation:true);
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
        if (op == "complete" && !member) return null;
        // Only repair the query snapshot. A standalone dangling member
        // otherwise consumes the next statement during parser recovery.
        int next = offset;
        while (next < source.Length && source.Text[next] is ' ' or '\t') next++;
        bool atLineEnd = next == source.Length || source.Text[next] is '\r' or '\n' or '}';
        bool dangling = start == offset && (offset == source.Length || !Identifier(source.Text[offset]));
        bool temporary = op == "complete" && (dangling || atLineEnd);
        if (temporary)
        {
            var insert = (dangling ? "__winc_cursor" : "") + (atLineEnd ? ";" : "");
            if (atLineEnd)
            {
                var stack = new Stack<char>();
                for (int k = start-1; k >= 0 && start-k <= 2048; k--)
                {
                    char c = source.Text[k];
                    if (c is ';' or '{' or '}' or '#') break;
                    if (c is ')' or ']') stack.Push(c);
                    if (c is not ('(' or '[')) continue;
                    if (stack.Count > 0) stack.Pop();
                    else if (insert.Length < 48) insert = insert.Insert(insert.Length-1, c == '(' ? ")" : "]");
                }
            }
            var scratch = new DocumentStore();
            foreach (var doc in sources.CaptureAll())
                scratch.Open(doc.Uri, doc.LanguageId, doc.Uri == uri
                    ? source.Text.Insert(offset, insert) : doc.Snapshot.Text, 1);
            files = new WorkspaceFileProvider(scratch);
        }
        var snapshot = Resolve(q.GetProperty("shader").GetString()!, q.GetProperty("line").GetInt32(),
            variant, files, temporary, shifts, token);
        if (snapshot == null || snapshot.Entry.Analysis.Status != GuardedAnalysisStatus.Accepted) return null;
        if (!temporary && snapshot.Dependencies.ContainsPath(new Uri(uri).LocalPath))
            dependencies = snapshot.Dependencies;
        var route = snapshot.Entry;
        int originalStart = start;
        var prefix = op is "overloads" or "scope" ? source.Text.Substring(start, offset-start) : "";
        if (shifts.TryGetValue(uri, out var edit))
        {
            offset = edit.ToOriginal(offset);
            start = edit.ToOriginal(start);
        }
        var analysis = route.Analysis;
        if (op == "callers")
        {
            // The graph belongs to the active expanded route. Do not retain
            // compositions or use the result across a dependency revision.
            return Reachable(route, uri, start, q.GetProperty("roots").EnumerateArray()
                .Select(e => e.GetString()!), token) ? new[] { new ProgramHit("reachable", "") }
                : Array.Empty<ProgramHit>();
        }
        if (op == "entry")
        {
            string? name = q.GetProperty("entry").GetString();
            return analysis.Declarations.Where(d => d.Symbol.Name == name && d.Symbol.FunctionSignature != null)
                .Select(d => Target(d.Composition, d.Symbol)).OfType<ProgramHit>().Distinct().ToArray();
        }
        if (op is "scope" or "overloads")
        {
            int left = originalStart;
            while (left >= 2 && source.Text[left-1] == ':' && source.Text[left-2] == ':')
            {
                left -= 2;
                while (left > 0 && Identifier(source.Text[left-1])) left--;
            }
            var scope = source.Text.Substring(left, originalStart-left);
            var visible = analysis.Declarations
                .Where(d => ReferenceEquals(d.Condition, route.Conditions.True))
                .Select(d => d.Symbol).Where(sym => {
                    string name = NamespaceProjection.Display(sym.Name);
                    if (op == "overloads") return sym.FunctionSignature != null && name == scope + prefix;
                    return name.StartsWith(scope, StringComparison.Ordinal) &&
                        name.IndexOf("::", scope.Length, StringComparison.Ordinal) < 0 &&
                        name.AsSpan(scope.Length).StartsWith(prefix, StringComparison.OrdinalIgnoreCase);
                })
                .Select(sym => new ProgramHit(NamespaceProjection.Display(sym.Name).Substring(scope.Length),
                    NamespaceProjection.Display(sym.Type.Name), signature: Signature(sym),
                    kind: sym.Kind switch { HlslSymbolKind.Function => 3, HlslSymbolKind.Structure => 22, _ => 6 }))
                .DistinctBy(h => op == "overloads" ? h.signature : h.name);
            if (op == "scope")
            {
                var aliases = EditorSyntax.Aliases(route.Preprocessing)
                    .Select(a => (Name: NamespaceProjection.Display(a.Name.Text), Type: NamespaceProjection.Display(a.Type)))
                    .Where(a => a.Name.StartsWith(scope, StringComparison.Ordinal) &&
                        a.Name.IndexOf("::", scope.Length, StringComparison.Ordinal) < 0 &&
                        a.Name.AsSpan(scope.Length).StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                    .Select(a => new ProgramHit(a.Name.Substring(scope.Length), a.Type,
                        signature: "typedef " + a.Type + " " + a.Name, kind: 22));
                visible = aliases.Concat(visible);
            }
            return visible.Take(512).ToArray();
        }
        if (op == "complete")
        {
            var result = GuardedLookup.CompleteMembers(analysis, route.Conditions, uri, start,
                "", token);
            if (result.Truncated) return null;
            if (result.Status != GuardedQueryStatus.Resolved || result.Candidates.Count == 0)
                return ChainMembers(route, uri, start, true, token);
            return result.Candidates.Select(c => new ProgramHit(c.Symbol.Name, NamespaceProjection.Display(c.Symbol.Type.Name)))
                .DistinctBy(h => h.name).ToArray();
        }
        if (start < offset) offset = start;
        if (!member && op is "definition" or "hover")
        {
            foreach (var region in analysis.Regions)
            foreach (int at in region.Composition.Offsets(uri, offset))
            {
                var origin = region.Composition.FindOriginToken(at, token.ThrowIfCancellationRequested);
                if (EditorSyntax.Get(origin)?.Alias is not { } alias ||
                    route.PhysicalSource(alias.Uri) is not { } file) continue;
                var a = file.GetPosition(alias.Span.Start);
                var b = file.GetPosition(alias.Span.End);
                return new[] { new ProgramHit(alias.Text, origin!.Text, alias.Uri, a.Line, a.Character,
                    b.Line, b.Character, "typedef " + NamespaceProjection.Display(origin.Text) + " " + alias.Text) };
            }
        }
        if (!member && op == "definition" && SourceDefinition(route, uri, offset, token) is { } original)
            return original;
        var query = GuardedLookup.Query(analysis,route.Conditions,uri,offset,token);
        if (!member && query.Status == GuardedQueryStatus.UnsupportedContext &&
            PastedResource(route, uri, offset, token) is { } resource) return new[] { resource };
        if (member && !query.Truncated && query.Status != GuardedQueryStatus.Resolved &&
            ChainMembers(route, uri, offset, false, token) is { } fields) return fields;
        if (member && query.Status == GuardedQueryStatus.NoBinding && !query.Truncated)
            return Array.Empty<ProgramHit>();
        if (query.Status != GuardedQueryStatus.Resolved || query.Truncated) return null;
        var mapped = NarrowCall(route, uri, offset, query.Candidates, token).Select(c => Target(c.Composition,c.Symbol))
            .OfType<ProgramHit>().Distinct().ToArray();
        return mapped.Length == 0 ? null : mapped;
    }

    // A texture parameter used solely for token pasting (e.g. tex##_ST)
    // has no binding in the expanded tree. Only link a unique active resource
    // when this exact argument feeds the paste operator.
    private static ProgramHit? PastedResource(RoutedHlslEntry route, string uri, int start,
        CancellationToken token)
    {
        var pp = route.Preprocessing;
        foreach (var fragment in pp.Output.Fragments)
        {
            var raw = fragment.Tokens;
            if (raw.Count == 0 || raw[0].Uri != uri || raw[0].Span.Start > start ||
                raw[^1].Span.End <= start || !ReferenceEquals(fragment.Condition, pp.Conditions.True)) continue;
            for (int i = 2; i + 1 < raw.Count; i++)
            {
                if (raw[i].Span.Start != start || raw[i-1].Text is not ("(" or ",") ||
                    raw[i+1].Text is not (")" or ",")) continue;
                int depth = 0, arg = 0;
                for (int j = i - 1; j > 0 && j >= i - 512; j--)
                {
                    if (raw[j].Text == ")") depth++;
                    if (raw[j].Text == "," && depth == 0) arg++;
                    if (raw[j].Text != "(" || depth-- != 0) continue;
                    var defs = pp.Macros.AtVersion(raw[j-1].Text, fragment.MacroVersion, token);
                    if (defs.Count != 1 || !ReferenceEquals(defs[0].Condition, pp.Conditions.True) ||
                        defs[0].Definition is not { Parameters: { } parameters } def || arg >= parameters.Count) break;
                    var body = def.Replacement;
                    if (!body.Zip(body.Skip(1)).Any(pair =>
                        pair.First.Text == parameters[arg] && pair.Second.Text == "##" ||
                        pair.First.Text == "##" && pair.Second.Text == parameters[arg])) break;
                    var hits = route.Analysis.Declarations.Where(d => d.Symbol.Name == raw[i].Text &&
                        d.Symbol.Type.Kind == HlslTypeKind.Resource && ReferenceEquals(d.Condition, pp.Conditions.True))
                        .Select(d => Target(d.Composition, d.Symbol)).OfType<ProgramHit>().Distinct().Take(2).ToList();
                    return hits.Count == 1 ? hits[0] : null;
                }
            }
        }
        return null;
    }

    private static string TypeKey(HlslType type)
    {
        if (type.ArrayDimension?.ConstantExtent is int n && type.ElementType != null)
            return TypeKey(type.ElementType) + "[" + n + "]";
        if (type.ResourceSyntax is { } resource)
            return type.Name + string.Concat(resource.GenericTokens.Select(t => t.Text));
        return type.Name;
    }

    private static string? ResourceElement(string resource, string operation)
    {
        int open = resource.IndexOf('<');
        string name = open < 0 ? resource : resource[..open];
        if (name is "ByteAddressBuffer" or "RWByteAddressBuffer")
            return operation switch { "Load" => "uint", "Load2" => "uint2", "Load3" => "uint3", "Load4" => "uint4", _ => null };
        if (open < 0 || !resource.EndsWith('>')) return null;
        var element = Substitution.Arguments(resource[(open+1)..^1])[0];
        if (name is "Buffer" or "RWBuffer" or "StructuredBuffer" or "RWStructuredBuffer")
            return operation is "[]" or "Load" ? element : null;
        if (name == "ConsumeStructuredBuffer" && operation == "Consume") return element;
        if (!name.StartsWith("Texture", StringComparison.Ordinal) &&
            !name.StartsWith("RWTexture", StringComparison.Ordinal)) return null;
        if (operation is "[]" or "Load") return element;
        if (name.StartsWith("RW", StringComparison.Ordinal) || name.Contains("MS", StringComparison.Ordinal)) return null;
        return operation switch {
            "Sample" or "SampleLevel" or "SampleBias" or "SampleGrad" => element,
            "SampleCmp" or "SampleCmpLevelZero" or "SampleCmpLevel" => "float",
            "Gather" or "GatherRed" or "GatherGreen" or "GatherBlue" or "GatherAlpha" =>
                Numeric.Parse(element) is { } n ? n.Scalar + "4" : null,
            _ => null
        };
    }

    private static IEnumerable<GuardedAggregateMember> Fields(RoutedHlslEntry route, string type)
    {
        var containers = route.Analysis.Declarations.Where(d => d.Symbol.Kind == HlslSymbolKind.Structure &&
            d.Symbol.Name == type && ReferenceEquals(d.Condition, route.Conditions.True)).Take(2).ToArray();
        return containers.Length != 1 ? Enumerable.Empty<GuardedAggregateMember>() :
            route.Analysis.Members.Where(m => m.Container == containers[0].Container &&
                ReferenceEquals(m.Condition, route.Conditions.True));
    }

    // The native lookup only handles a simple name before the dot.
    private ProgramHit[]? ChainMembers(RoutedHlslEntry route, string uri, int start,
        bool complete, CancellationToken token)
    {
        foreach (var region in route.Analysis.Regions)
        {
            token.ThrowIfCancellationRequested();
            var unit = region.Composition;
            foreach (var at in unit.Offsets(uri, start))
            foreach (var expr in unit.Semantics.ExpressionTypes.Keys)
            {
                if (expr.Kind != HlslNodeKind.MemberExpression ||
                    expr.Elements.LastOrDefault() is not HlslToken field || field.Span.Start != at ||
                    expr.Elements[0] is not HlslNode owner) continue;
                if (owner.Kind == HlslNodeKind.NameExpression)
                {
                    // An overlay-only structure was removed. A name-only workspace
                    // fallback can resurrect its field from another translation unit.
                    if (closedTypes.Count != 0 &&
                        unit.Semantics.ExpressionTypes.TryGetValue(owner, out var receiver) &&
                        receiver.Kind == HlslTypeKind.Unknown && closedTypes.Contains(receiver.Name) &&
                        unit.Semantics.Bindings.Any(b => b.Span.Equals(owner.Span) && b.Candidates.Count == 1) &&
                        !route.Analysis.Declarations.Any(d => d.Symbol.Name == receiver.Name))
                        return Array.Empty<ProgramHit>();
                    continue;
                }
                if (ArgumentType(route, unit, owner, token) is not { } type) return null;
                var hits = Fields(route, type).Where(m => complete || m.Symbol.Name == field.Text)
                    .Select(m => Target(m.Composition, m.Symbol)).OfType<ProgramHit>().Distinct().ToArray();
                return hits.Length == 0 ? null : hits;
            }
        }
        return null;
    }

    // Each region is bound separately. Recover cross-region field types from
    // source origins, and infer swizzles only on verified vector receivers.
    private static string? ArgumentType(RoutedHlslEntry route, ComposedHlsl unit,
        HlslNode node, CancellationToken token, int depth = 0)
    {
        token.ThrowIfCancellationRequested();
        if (depth > 12 || !unit.Semantics.ExpressionTypes.TryGetValue(node, out var type)) return null;
        var child = node.Elements.OfType<HlslNode>().FirstOrDefault();
        if (node.Kind is HlslNodeKind.ParenthesizedExpression or HlslNodeKind.UnaryExpression && child != null)
            return ArgumentType(route, unit, child, token, depth+1);
        if (node.Kind == HlslNodeKind.NameExpression && node.Elements[0] is HlslToken word &&
            word.Text is "true" or "false") return "bool";
        if (node.Kind == HlslNodeKind.NameExpression && type.Kind == HlslTypeKind.Unknown &&
            node.Elements[0] is HlslToken id && (type.Name == "?" || type.Name == id.Text))
        {
            var globals = route.Analysis.Declarations.Where(d => d.Symbol.Kind == HlslSymbolKind.Variable &&
                d.Symbol.Name == id.Text && ReferenceEquals(d.Condition, route.Conditions.True)).Take(2).ToArray();
            if (globals.Length == 1) return TypeKey(globals[0].Symbol.Type);
            if (type.Name == id.Text) return null;
        }
        if (node.Kind == HlslNodeKind.IndexExpression && child != null &&
            type.Kind == HlslTypeKind.Unknown &&
            ArgumentType(route, unit, child, token, depth+1) is { } obj)
            return ResourceElement(obj, "[]");
        if (node.Kind == HlslNodeKind.CallExpression && child?.Kind == HlslNodeKind.MemberExpression &&
            child.Elements[0] is HlslNode receiverNode && child.Elements[^1] is HlslToken method &&
            ArgumentType(route, unit, receiverNode, token, depth+1) is { } resource)
            return ResourceElement(resource, method.Text);
        if (node.Kind == HlslNodeKind.IndexExpression && child != null &&
            unit.Semantics.ExpressionTypes.TryGetValue(child, out var matrix) &&
            matrix.Kind == HlslTypeKind.Matrix && matrix.ElementType != null)
            return matrix.ElementType.Name + matrix.Name[^1];
        if (node.Kind == HlslNodeKind.ConditionalExpression)
        {
            var arms = node.Elements.OfType<HlslNode>().Skip(1).ToArray();
            if (arms.Length != 2) return null;
            var left = ArgumentType(route, unit, arms[0], token, depth+1);
            return left != null && left == ArgumentType(route, unit, arms[1], token, depth+1) ? left : null;
        }
        if (node.Kind == HlslNodeKind.BinaryExpression && child != null &&
            node.Elements.LastOrDefault() is HlslNode rhs && node.Elements[1] is HlslToken op &&
            op.Text is "+" or "-" or "*" or "/" or "%")
        {
            var lhsType = ArgumentType(route, unit, child, token, depth+1);
            return lhsType != null && lhsType == ArgumentType(route, unit, rhs, token, depth+1) ? lhsType : null;
        }
        if (node.Kind == HlslNodeKind.CallExpression && child?.Kind == HlslNodeKind.NameExpression &&
            type.Kind == HlslTypeKind.Unknown && unit.Original(child.Span) is { } name)
        {
            var found = GuardedLookup.Query(route.Analysis, route.Conditions, name.Uri, name.Span.Start, token);
            if (found.Truncated || found.Status != GuardedQueryStatus.Resolved) return null;
            int count = node.Elements.OfType<HlslNode>().Count()-1;
            var candidates = found.Candidates.Where(c => c.Symbol.FunctionSignature != null &&
                GuardedReferenceArity.Keep(c, count)).ToArray();
            var resolved = ResolveCall(route, unit, node, candidates, token, depth+1);
            var returns = (resolved?.Select(m => m.Result) ?? candidates.Where(c => Template(c) == null)
                .Select(c => TypeKey(c.Symbol.Type))).Distinct().Take(2).ToArray();
            return returns.Length == 1 ? returns[0] : null;
        }
        if (node.Kind == HlslNodeKind.LiteralExpression && node.Elements.FirstOrDefault() is HlslToken literal)
        {
            var text = literal.Text;
            if (text is "true" or "false") return "bool";
            if (text.EndsWith("u", StringComparison.OrdinalIgnoreCase)) return "uint";
            if (text.StartsWith("0x", StringComparison.OrdinalIgnoreCase)) return "int";
            if (text.EndsWith("h", StringComparison.OrdinalIgnoreCase)) return "half";
            if (text.EndsWith("f", StringComparison.OrdinalIgnoreCase)) return "float";
        }
        if (type.Name != "?" && (type.Kind != HlslTypeKind.Unknown ||
            node.Kind != HlslNodeKind.CallExpression)) return TypeKey(type);
        if (node.Kind == HlslNodeKind.MemberExpression && child != null &&
            node.Elements.LastOrDefault() is HlslToken field)
        {
            string mask = field.Text;
            var receiver = ArgumentType(route, unit, child, token, depth+1);
            if (mask.Length is >= 1 and <= 4 && receiver is { } vec &&
                vec.Length > 1 && vec[^1] is >= '1' and <= '4' &&
                vec[..^1] is "float" or "half" or "int" or "uint" or "bool" or "double" or "min16float")
            {
                int n = vec[^1]-'0';
                if (mask.All("xyzw"[..n].Contains) || mask.All("rgba"[..n].Contains))
                    return mask.Length == 1 ? vec[..^1] : vec[..^1] + mask.Length;
            }
            if (unit.Original(field.Span) is { } origin)
            {
                var found = GuardedLookup.Query(route.Analysis, route.Conditions, origin.Uri, origin.Span.Start, token);
                if (!found.Truncated && found.Status == GuardedQueryStatus.Resolved && found.Candidates.Count == 1)
                    return TypeKey(found.Candidates[0].Symbol.Type);
            }
            if (receiver != null)
            {
                var fields = Fields(route, receiver).Where(f => f.Symbol.Name == mask).Take(2).ToArray();
                if (fields.Length == 1) return TypeKey(fields[0].Symbol.Type);
            }
        }
        return null;
    }

    // Count the arguments on the expanded call tree, never by counting commas
    // in source text. Keep all candidates when the evidence is inconclusive.
    private static IReadOnlyList<GuardedLookupCandidate> NarrowCall(RoutedHlslEntry route,
        string uri, int offset, IReadOnlyList<GuardedLookupCandidate> candidates, CancellationToken token)
    {
        if (candidates.Count < 2 || candidates.Any(c => c.Symbol.Kind != HlslSymbolKind.Function))
            return candidates;
        try
        {
            var selected = new List<GuardedLookupCandidate>();
            foreach (var region in route.Analysis.Regions)
            {
                var composition = region.Composition;
                foreach (int at in composition.Offsets(uri, offset))
                {
                    var binding = composition.Semantics.Bindings.FirstOrDefault(b => b.Span.Start == at);
                    if (binding == null || GuardedReferenceArity.Count(composition, binding.Span, token) is not int count)
                        return candidates;
                    var matches = candidates.Where(c => GuardedReferenceArity.Keep(c, count)).ToArray();
                    if (matches.Length == 0) return candidates;
                    var call = composition.Semantics.ExpressionTypes.Keys.FirstOrDefault(n =>
                        n.Kind == HlslNodeKind.CallExpression && n.Elements[0].Span.Equals(binding.Span));
                    if (matches.Length > 1 && call != null &&
                        ResolveCall(route, composition, call, matches, token) is { } best)
                    {
                        selected.AddRange(best.Select(m => m.Candidate));
                        continue;
                    }
                    var ranked = matches.Length > 1
                        ? GuardedReferenceArity.Rank(route.Analysis, route.Conditions, region, binding.Span, matches, token)
                        : null;
                    selected.AddRange(ranked is { Count: > 0 } ? ranked : matches);
                }
            }
            return selected.Count == 0 ? candidates : selected;
        }
        catch (GuardedQueryBudgetException) { return candidates; }
    }

    // Macro invocations can disappear entirely in the expanded program.
    // Use the version at the physical use, before subsequent redefinitions.
    private static ProgramHit[]? SourceDefinition(RoutedHlslEntry route, string uri, int start,
        CancellationToken token)
    {
        var pp = route.Preprocessing;
        var result = new List<ProgramHit>();
        void Add(MacroToken name, string kind)
        {
            if (!name.HasPhysicalSource || route.PhysicalSource(name.Uri) is not { } file ||
                name.Span.End > file.Length) return;
            var a = file.GetPosition(name.Span.Start);
            var b = file.GetPosition(name.Span.End);
            result.Add(new(name.Text, kind, name.Uri, a.Line, a.Character, b.Line, b.Character));
        }
        foreach (var fragment in pp.Output.Fragments)
        {
            var tokens = fragment.Tokens;
            if (tokens.Count == 0 || tokens[0].Uri != uri || tokens[0].Span.Start > start ||
                tokens[^1].Span.End <= start || !ReferenceEquals(fragment.Condition, pp.Conditions.True)) continue;
            for (int i = 0; i < tokens.Count; i++)
            {
                if (tokens[i].Span.Start != start) continue;
                var name = tokens[i].Text;
                var bindings = pp.Macros.AtVersion(name, fragment.MacroVersion, token);
                foreach (var binding in bindings)
                {
                    if (binding.Definition is not { } def || !ReferenceEquals(binding.Condition, pp.Conditions.True)) continue;
                    if (def.Parameters == null || (i + 1 < tokens.Count && tokens[i+1].Text == "("))
                        Add(def.Name, "macro");
                }
                if (i + 1 < tokens.Count && tokens[i+1].Text == "::")
                {
                    foreach (var f in pp.Output.Fragments)
                    {
                        if (!ReferenceEquals(f.Condition, pp.Conditions.True)) continue;
                        for (int j = 1; j < f.Tokens.Count; j++)
                            if (f.Tokens[j-1].Text == "namespace" && f.Tokens[j].Text == name)
                                Add(f.Tokens[j], "namespace");
                    }
                }
                break;
            }
        }
        return result.Count > 0 ? result.Distinct().ToArray() : null;
    }

    private static string? Signature(HlslSymbol symbol)
    {
        if (symbol.Kind == HlslSymbolKind.Structure) return "struct " + NamespaceProjection.Display(symbol.Name);
        if (symbol.Signature is not { } raw) return null;
        return string.Join(" ", raw.Split(' ').Select(NamespaceProjection.Display))
            .Replace(" ( ", "(").Replace(" )", ")").Replace(" ,", ",").Replace(" [ ", "[").Replace(" ]", "]").Replace(" < ", "<").Replace(" >", ">");
    }

    private static ProgramHit? Target(ComposedHlsl composition,HlslSymbol symbol)
    {
        if (composition.Original(symbol.Declaration) is not { } origin) return null;
        var start = origin.Source.GetPosition(origin.Span.Start);
        var end = origin.Source.GetPosition(origin.Span.End);
        var signature = Signature(symbol);
        var info = EditorSyntax.Get(composition.FindOriginToken(symbol.Declaration.Start, static () => {}));
        if (info?.Parameters is { } args)
            signature = "template<" + string.Join(", ", args.Select((t,i) => info.Kinds![i] + " " + t)) + "> " + signature;
        if (info?.Specialization is { } special && signature != null && signature.IndexOf('(') is int at && at > 0)
            signature = signature.Insert(at, "<" + string.Join(", ", special) + ">");
        return new ProgramHit(NamespaceProjection.Display(symbol.Name), NamespaceProjection.Display(symbol.Type.Name),
            origin.Uri, start.Line, start.Character, end.Line, end.Character, signature);
    }
}

internal sealed record ProgramHit(string name, string type, string? uri=null,
    int line=0,int column=0,int endLine=0,int endColumn=0,string? signature=null,int kind=5);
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
