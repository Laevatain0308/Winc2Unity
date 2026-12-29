using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using ShaderLab.Preprocessing;
using ShaderLab.Semantics;
using ShaderLab.Syntax.Hlsl;
using ShaderLab.Text;
using ShaderLab.Workspaces;

namespace ShaderLab.LanguageServer.Analysis;

public sealed partial class RoutedHlslEntry
{
    private RoutedHlslEntry(RoutedHlslEntry basis, DependencySnapshot files,
        GuardedPreprocessingResult preprocessing, GuardedDeclarations analysis)
    {
        Span = basis.Span;
        segments = basis.segments;
        uri = basis.uri;
        provider = basis.provider;
        configuration = basis.configuration;
        host = basis.host;
        snapshot = files;
        effectiveInitialMacros = basis.effectiveInitialMacros;
        Preprocessing = preprocessing;
        Conditions = preprocessing.Conditions;
        Analysis = analysis;
    }

    internal RoutedHlslEntry? EditFunction(WorkspaceFile before, WorkspaceFile after,
        DependencySnapshot files, CancellationToken token)
    {
        if (Analysis.Status != GuardedAnalysisStatus.Accepted || Preprocessing.Status != GuardedAnalysisStatus.Accepted)
            return null;
        var a = before.Snapshot.Text;
        var b = after.Snapshot.Text;
        int prefix = a.AsSpan().CommonPrefixLength(b);
        int delta = b.Length-a.Length;
        var tail = new List<GuardedDeclaration>();
        int first = -1, last = -1;
        foreach (var d in Analysis.Declarations)
        {
            token.ThrowIfCancellationRequested();
            var map = d.Composition.Map;
            if (map.Count == 0 || map[0].Origin.Uri != before.Uri || map[^1].Origin.Span.End <= prefix) continue;
            if (map[0].Origin.Span.Start < 0 || map[^1].Origin.Span.End > a.Length ||
                d.Symbol.FunctionSignature == null || !ReferenceEquals(d.Condition, Conditions.True)
                || map[^1].Origin.Text != "}" || map[^1].Origin.Uri != before.Uri
                || map[0].Origin.Span.Start < last) return null;
            if (EditorSyntax.Get(d.Composition.FindOriginToken(d.Symbol.Declaration.Start,
                token.ThrowIfCancellationRequested))?.Parameters != null) return null;
            if (first < 0)
            {
                int brace = 0;
                while (brace < map.Count && map[brace].Origin.Text != "{") brace++;
                if (brace == map.Count || prefix < map[brace].Origin.Span.End) return null;
                int close = map[^1].Origin.Span.Start;
                if (close + delta < prefix || !a.AsSpan(close).SequenceEqual(b.AsSpan(close+delta))) return null;
                first = map[0].Origin.Span.Start;
            }
            tail.Add(d);
            last = map[^1].Origin.Span.End;
        }
        if (first < 0 || tail.Count > 64) return null;
        try
        {
            var fresh = EditorSyntax.RewriteFunctions(Preprocessing, before.Uri, before.Snapshot, after.Snapshot,
                first, last, token, out var changed);
            if (fresh == null || changed == null || changed.Count != tail.Count) return null;
            var replacements = new Dictionary<ComposedHlsl, ComposedHlsl>();
            for (int i=0; i<tail.Count; i++)
            {
                var old = tail[i];
                var raw = changed[i];
                if (old.IncludeInstance != raw.IncludeInstance || !ReferenceEquals(raw.Condition, Conditions.True))
                    return null;
                var map = old.Composition.Map;
                if (i > 0 && (map.Count != raw.Tokens.Count ||
                    map.Where((item,k) => item.Origin.Text != raw.Tokens[k].Text).Any())) return null;
                var unit = i > 0 ? old.Composition.Remap(raw.Tokens, files) : ComposedHlsl.Create(new ConditionalCandidate(new MacroEnvironment(), raw.Tokens.ToList(),
                    new List<string>()), files, uri, host, token);
                var symbols = unit.Semantics.RootScope.Symbols;
                if (unit.Semantics.Parse.Diagnostics.Count != 0 || symbols.Count != 1 ||
                    symbols[0].FunctionSignature == null || symbols[0].Signature != old.Symbol.Signature ||
                    symbols[0].Name != old.Symbol.Name || unit.Semantics.RootScope.Children.Any(c => !c.IsClosed))
                    return null;
                replacements.Add(old.Composition, unit);
            }
            return new RoutedHlslEntry(this, files, fresh, Analysis.ReplaceBodies(replacements));
        }
        catch (GuardedAnalysisException) { return null; }
        catch (ArgumentException) { return null; }
    }
}

public sealed partial class GuardedDeclarations
{
    // Direct lookup only probes physical SourceParts at one offset. Preserve
    // every overlapping expansion, but leave the full invocation-origin
    // index lazy for completion, whose probes can cross physical files.
    internal GuardedCallSites? SitesAt(string uri, int offset, CancellationToken token)
    {
        if (Volatile.Read(ref callSites) is { } ready) return ready;
        if (Volatile.Read(ref callSitesFactory) == null) return CallSites;
        var regions = new List<GuardedRegionAnalysis>();
        bool possible = false;
        foreach (var r in Regions)
        {
            token.ThrowIfCancellationRequested();
            if (!r.Composition.MayContainSourceOffset(uri, offset)) continue;
            regions.Add(r);
            var map = r.Composition.Map;
            for (int i = 2; !possible && i < map.Count; i++)
            {
                if (map[i-1].Origin.Text != "." || map[i-2].Origin.Text != ")") continue;
                var origin = map[i].Origin;
                possible = origin.Uri == uri && origin.SourceParts.Any(p => p.Start <= offset && offset < p.End);
            }
        }
        return possible ? GuardedCallSites.Build(regions, token) : null;
    }

    // Header identities and aggregate type slots are unchanged. Invalidate
    // all lazy call-site indices; they contain AST nodes from replaced bodies.
    internal GuardedDeclarations ReplaceBodies(Dictionary<ComposedHlsl, ComposedHlsl> edits)
    {
        var declarations = Declarations.Select(d => edits.TryGetValue(d.Composition, out var unit)
            ? new GuardedDeclaration(d.Condition, d.IncludeInstance, unit.Semantics.RootScope.Symbols[0], unit)
            : d).ToList();
        var regions = Regions.Select(r => edits.TryGetValue(r.Composition, out var unit)
            ? new GuardedRegionAnalysis(r.Ordinal, r.Condition, r.IncludeInstance, unit) : r).ToList();
        var updated = new GuardedDeclarations(declarations, new(), regions, Members.ToList()) {DeclaredTypes = DeclaredTypes};
        updated.callSitesFactory = () => GuardedCallSites.Build(updated.Regions, CancellationToken.None, 16000000, 16000000);
        return updated;
    }
}
