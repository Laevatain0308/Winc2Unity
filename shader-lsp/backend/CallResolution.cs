using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;
using System.Runtime.CompilerServices;
using ShaderLab.LanguageServer.Analysis;
using ShaderLab.Preprocessing;
using ShaderLab.Semantics;
using ShaderLab.Syntax.Hlsl;
using ShaderLab.Text;

namespace ShaderLab.LanguageServer;

internal sealed partial class ProgramAnalysis
{
    // Syntax is reusable across revisions. Bound edges are owned by exactly one
    // expanded route: an unchanged call can bind differently after a header edit.
    private static readonly ConditionalWeakTable<HlslSemanticResult, HlslNode[]> callSyntax = new();
    private static readonly ConditionalWeakTable<RoutedHlslEntry, CallGraph> graphs = new();

    private sealed class CallGraph
    {
        private readonly ILookup<string, GuardedDeclaration> names;
        private readonly Dictionary<GuardedDeclaration, GuardedDeclaration[]> edges = new();
        private readonly Dictionary<string, HashSet<GuardedDeclaration>> reachable = new();

        public CallGraph(RoutedHlslEntry route) => names = route.Analysis.Declarations
            .Where(d => d.Symbol.FunctionSignature != null).ToLookup(d => d.Symbol.Name, StringComparer.Ordinal);

        private GuardedDeclaration[] Targets(RoutedHlslEntry route, GuardedDeclaration caller, CancellationToken token)
        {
            if (edges.TryGetValue(caller, out var previous)) return previous;
            var unit = caller.Composition;
            var targets = new HashSet<GuardedDeclaration>();
            var calls = callSyntax.GetValue(unit.Semantics, s => s.ExpressionTypes.Keys
                .Where(n => n.Kind == HlslNodeKind.CallExpression).ToArray());
            foreach (var call in calls)
            {
                token.ThrowIfCancellationRequested();
                if (call.Elements[0] is not HlslNode { Kind: HlslNodeKind.NameExpression } name ||
                    name.Elements[0] is not HlslToken callee || !names.Contains(callee.Text)) continue;
                int count = call.Elements.OfType<HlslNode>().Count()-1;
                var possible = names[callee.Text].Where(d => d.Symbol.FunctionSignature?.IsComplete != true ||
                    d.Symbol.FunctionSignature.Parameters.Count == count).ToArray();
                if (possible.Length > 1)
                {
                    var candidates = possible.Select(d => new GuardedLookupCandidate(d.Condition, d.Symbol, d.Composition)).ToArray();
                    if (ResolveCall(route, unit, call, candidates, token) is { } best)
                    {
                        foreach (var m in best)
                            targets.Add(possible[Array.IndexOf(candidates, m.Candidate)]);
                        continue;
                    }
                }
                // An incomplete argument is not evidence against an overload.
                targets.UnionWith(possible);
            }
            return edges[caller] = targets.ToArray();
        }

        public bool Contains(RoutedHlslEntry route, string root, string uri, int offset, CancellationToken token)
        {
            if (!reachable.TryGetValue(root, out var seen))
            {
                seen = new HashSet<GuardedDeclaration>();
                var pending = new Stack<GuardedDeclaration>(names[root]);
                while (pending.TryPop(out var d))
                {
                    token.ThrowIfCancellationRequested();
                    if (!seen.Add(d)) continue;
                    foreach (var target in Targets(route, d, token)) pending.Push(target);
                }
                reachable[root] = seen;
            }
            return seen.Any(d => d.Composition.Offsets(uri, offset).Any());
        }
    }

    private static bool Reachable(RoutedHlslEntry route, string uri, int offset,
        IEnumerable<string> roots, CancellationToken token)
    {
        var graph = graphs.GetValue(route, r => new CallGraph(r));
        return roots.Any(root => graph.Contains(route, root, uri, offset, token));
    }

    private readonly record struct Numeric(string Scalar, int Rows, int Columns)
    {
        public static Numeric? Parse(string name)
        {
            int rows = 0, columns = 0;
            if (name.Length > 1 && name[^1] is >= '1' and <= '4')
            {
                columns = name[^1] - '0';
                name = name[..^1];
                if (name.Length > 2 && name[^1] == 'x' && name[^2] is >= '1' and <= '4')
                {
                    rows = name[^2] - '0';
                    name = name[..^2];
                }
            }
            return name is "float" or "half" or "double" or "int" or "uint" or "bool" or
                "min16float" or "min16int" or "min16uint" or "min10float" or "min12int"
                ? new Numeric(name, rows, columns) : null;
        }
    }

    private static int FloatRank(string name) => name switch
    {
        "min10float" => 1, "min16float" => 2, "half" => 3, "float" => 4, "double" => 5, _ => 0
    };

    // HLSL Overload.ICS: conversion sequences are compared per argument.
    // A shape reduction always ranks below a non-truncating conversion.
    private static int Conversion(string actual, string expected)
    {
        if (actual == expected) return 0;
        if (Numeric.Parse(actual) is not { } a || Numeric.Parse(expected) is not { } b) return -1;
        bool promote = (FloatRank(a.Scalar) > 0 && FloatRank(a.Scalar) < FloatRank(b.Scalar)) ||
            (a.Scalar is "min12int" or "min16int" && b.Scalar == "int") ||
            (a.Scalar == "min16uint" && b.Scalar == "uint");
        int scalar = a.Scalar == b.Scalar ? 0 : promote ? 1 : 2;
        if (a.Rows == b.Rows && a.Columns == b.Columns) return 2 * scalar;
        if (a.Columns == 0) return 2 * scalar + 1;
        if (b.Columns == 0 || ((a.Rows == 0) == (b.Rows == 0) && a.Rows >= b.Rows && a.Columns >= b.Columns))
            return 6 + scalar;
        return -1;
    }

    private sealed record Match(GuardedLookupCandidate Candidate, int[] Costs, string Result, int Priority)
    {
        public bool BetterThan(Match other)
        {
            bool better = false;
            for (int i = 0; i < Costs.Length; i++)
            {
                if (Costs[i] > other.Costs[i]) return false;
                if (Costs[i] < other.Costs[i]) better = true;
            }
            return better || Priority < other.Priority;
        }
    }

    private static string[]? Template(GuardedLookupCandidate c) =>
        EditorSyntax.Get(c.Composition.FindOriginToken(c.Symbol.Declaration.Start, static () => {}))?.Parameters;

    // Deduce only complete type/value slots. Keep explicit arguments fixed
    // so normal conversion ranking still applies after substitution.
    private sealed class Substitution
    {
        private readonly string[] names;
        private readonly string[] kinds;
        private readonly string?[] bound;
        private readonly int fixedCount;

        public Substitution(EditorSyntax.Info info, int count)
        {
            names = info.Parameters!;
            kinds = info.Kinds!;
            bound = new string?[names.Length];
            fixedCount = count;
        }

        public bool Complete => bound.All(v => v != null);
        public bool Bind(int i, string value)
        {
            bool integer = uint.TryParse(value, out _);
            bool signed = int.TryParse(value, out _);
            bool boolean = value is "true" or "false";
            if (kinds[i] switch { "uint" => !integer, "int" => !signed, "bool" => !boolean, _ => integer || signed || boolean })
                return false;
            if (bound[i] != null) return bound[i] == value;
            bound[i] = value;
            return true;
        }

        public static string[] Arguments(string list)
        {
            var parts = new List<string>();
            int depth = 0, start = 0;
            for (int i = 0; i < list.Length; i++)
            {
                if (list[i] == '<') depth++;
                else if (list[i] == '>') depth--;
                else if (list[i] == ',' && depth == 0)
                {
                    parts.Add(list[start..i].Trim());
                    start = i+1;
                }
            }
            parts.Add(list[start..].Trim());
            return parts.ToArray();
        }

        public string? Apply(string pattern, string? actual = null, int depth = 0)
        {
            if (depth > 12) return null;
            int slot = Array.IndexOf(names, pattern);
            if (slot >= 0)
            {
                if (actual != null && slot >= fixedCount && !Bind(slot, actual)) return null;
                return bound[slot];
            }
            int angle = pattern.IndexOf('<');
            if (angle <= 0 || !pattern.EndsWith('>')) return pattern;
            var outer = pattern[..angle];
            var parts = Arguments(pattern[(angle+1)..^1]);
            string[]? values = null;
            if (actual != null)
            {
                if (Numeric.Parse(actual) is { } n && n.Columns != 0 && outer == (n.Rows == 0 ? "vector" : "matrix"))
                    values = n.Rows == 0 ? new[] {n.Scalar, n.Columns.ToString()} :
                        new[] {n.Scalar, n.Rows.ToString(), n.Columns.ToString()};
                else if (actual.StartsWith(outer + "<", StringComparison.Ordinal) && actual.EndsWith('>'))
                    values = Arguments(actual[(angle+1)..^1]);
            }
            for (int i=0; i<parts.Length; i++)
            {
                var value = Apply(parts[i], values?.Length == parts.Length ? values[i] : null, depth+1);
                if (value == null) return null;
                parts[i] = value;
            }
            if (outer is "vector" or "matrix")
            {
                if (parts.Length != (outer == "vector" ? 2 : 3) ||
                    parts.Skip(1).Any(v => v.Length != 1 || v[0] is < '1' or > '4')) return null;
                return parts[0] + string.Join("x", parts.Skip(1));
            }
            return outer + "<" + string.Join(",", parts) + ">";
        }
    }

    private static Match[]? ResolveCall(RoutedHlslEntry route, ComposedHlsl unit,
        HlslNode call, GuardedLookupCandidate[] matches, CancellationToken token, int depth = 0)
    {
        if (depth > 12 || matches.Length is 0 or > 256) return null;
        var args = call.Elements.OfType<HlslNode>().Skip(1).ToArray();
        if (args.Length > 64) return null;
        var types = args.Select(a => ArgumentType(route, unit, a, token, depth)).ToArray();
        if (types.Any(t => t == null || t == "?")) return null;
        var supplied = EditorSyntax.Get(unit.FindOriginToken(call.Elements[0].Span.Start,
            token.ThrowIfCancellationRequested))?.Arguments;
        var viable = new List<Match>();
        foreach (var candidate in matches)
        {
            token.ThrowIfCancellationRequested();
            if (candidate.Symbol.FunctionSignature is not { } signature) return null;
            var parameters = signature.Parameters;
            if (parameters.Count < args.Length) continue;
            if (!signature.IsComplete)
            {
                var parse = candidate.Composition.Semantics.Parse;
                var function = parse.Root.Elements.OfType<HlslNode>().FirstOrDefault(f =>
                    f.Kind == HlslNodeKind.Function && f.Span.Contains(candidate.Symbol.Declaration.Start));
                if (function == null || parse.Diagnostics.Count != 0) return null;
                var syntax = function.Elements.OfType<HlslNode>().Where(p => p.Kind == HlslNodeKind.Parameter).ToArray();
                if (syntax.Length != parameters.Count || parameters.Any(p => p.Type.Name == "?")) return null;
                if (syntax.Skip(types.Length).Any(p => !p.Elements.OfType<HlslToken>().Any(t => t.Text == "="))) continue;
            }
            var info = EditorSyntax.Get(candidate.Composition.FindOriginToken(candidate.Symbol.Declaration.Start,
                token.ThrowIfCancellationRequested));
            Substitution? substitution = null;
            int priority = 1;
            if (info?.Specialization is { } special)
            {
                if (supplied != null && !special.SequenceEqual(supplied)) continue;
                priority = supplied == null ? 1 : 0;
            }
            else if (info?.Parameters is { } generic)
            {
                if (supplied?.Length > generic.Length) continue;
                substitution = new Substitution(info, supplied?.Length ?? 0);
                if (supplied != null && !supplied.Select((v,i) => substitution.Bind(i,v)).All(ok => ok)) continue;
                priority = 2;
            }
            else if (supplied != null) continue;
            var costs = new int[types.Length];
            bool valid = true;
            for (int i = 0; i < types.Length; i++)
            {
                string expected = TypeKey(parameters[i].Type);
                string actual = types[i]!;
                if (substitution != null)
                {
                    if (substitution.Apply(expected, actual) is not { } concrete) {valid = false; break;}
                    expected = concrete;
                }
                int cost = Conversion(actual, expected);
                if (cost < 0) { valid = false; break; }
                // Writable arguments also require a viable copy back.
                if (parameters[i].Modifiers.Any(m => m is "out" or "inout") &&
                    (args[i].Kind is not (HlslNodeKind.NameExpression or HlslNodeKind.MemberExpression or HlslNodeKind.IndexExpression)
                     || Conversion(expected, actual) < 0)) { valid = false; break; }
                costs[i] = cost;
            }
            if (!valid || substitution?.Complete == false) continue;
            var result = TypeKey(candidate.Symbol.Type);
            if (substitution != null)
            {
                if (substitution.Apply(result) is not { } concrete) continue;
                result = concrete;
            }
            viable.Add(new Match(candidate, costs, result, priority));
        }
        if (viable.Count == 0) return null;
        return viable.Where(m => !viable.Any(n => n.BetterThan(m))).ToArray();
    }
}
