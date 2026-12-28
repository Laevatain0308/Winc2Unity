using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Threading;

namespace ShaderLab.Preprocessing;

// This records actual macro lookups, including negative lookups, replacement
// chains and names manufactured by ##. Never transfer symbolic conditions.
internal sealed class ExpansionReads
{
    internal readonly record struct Read(string Name, bool Bound, MacroDefinition? Definition);
    private readonly Dictionary<string, Read> reads = new(StringComparer.Ordinal);
    internal bool Valid = true;

    internal void Record(string name, IReadOnlyList<ConditionalMacroBinding> values, PresenceConditions arena)
    {
        if (!Valid || reads.ContainsKey(name)) return;
        if (reads.Count >= 1024 || values.Count > 1 ||
            (values.Count == 1 && !ReferenceEquals(values[0].Condition, arena.True)))
        {
            Valid = false;
            return;
        }
        reads.Add(name, new(name, values.Count == 1, values.Count == 1 ? values[0].Definition : null));
    }

    internal Read[] Freeze() => reads.Values.ToArray();
}

internal static class ExpansionReuse
{
    // A raw lexeme is tied to its physical source. Buckets die with that
    // lexeme, including overlay edits not transferred by ReuseUnchangedSlices.
    private static readonly ConditionalWeakTable<MacroToken, List<Entry>> cache = new();
    private sealed record Part(IReadOnlyList<MacroToken> Tokens, IReadOnlyCollection<string> Undefined);
    private sealed record Entry(IReadOnlyList<MacroToken> Input, ExpansionReads.Read[] Reads, Part[] Parts)
    {
        internal bool Matches(ConditionalOutputFragment fragment, ConditionalMacroBindings macros,
            PresenceConditions arena, CancellationToken token)
        {
            if (Input.Count != fragment.Tokens.Count) return false;
            for (int i = 0; i < Input.Count; i++)
                if (!ReferenceEquals(Input[i], fragment.Tokens[i])) return false;
            foreach (var read in Reads)
            {
                var current = macros.AtVersion(read.Name, fragment.MacroVersion, token);
                if (!read.Bound) { if (current.Count != 0) return false; continue; }
                if (current.Count != 1 || !ReferenceEquals(current[0].Condition, arena.True) ||
                    !ReferenceEquals(current[0].Definition, read.Definition)) return false;
            }
            return true;
        }
    }

    internal static IEnumerable<GuardedExpansionResult> Expand(ConditionalOutputFragment fragment,
        ConditionalMacroBindings macros, PresenceConditions arena, CancellationToken cancellation)
    {
        var input = fragment.Tokens;
        bool eligible = ReferenceEquals(fragment.Condition, arena.True) && input.Count is > 0 and <= 8192;
        var bucket = eligible ? cache.GetValue(input[0], static _ => new(2)) : null;
        if (bucket != null)
        {
            Entry? hit = null;
            lock (bucket)
                foreach (var item in bucket)
                    if (item.Matches(fragment, macros, arena, cancellation)) { hit = item; break; }
            if (hit != null)
            {
                foreach (var part in hit.Parts)
                {
                    cancellation.ThrowIfCancellationRequested();
                    yield return new GuardedExpansionResult(new() { new(arena.True, part.Tokens, part.Undefined) }, new())
                        { Status = GuardedAnalysisStatus.Accepted };
                }
                yield break;
            }
        }
        var reads = bucket == null ? null : new ExpansionReads();
        var parts = new List<Part>();
        int count = 0;
        var chunk = new List<MacroToken>();
        int parentheses = 0;
        for (int i = 0; i < input.Count; i++)
        {
            cancellation.ThrowIfCancellationRequested();
            var token = input[i];
            chunk.Add(token);
            if (token.Text == "(") parentheses++;
            else if (token.Text == ")") parentheses--;
            if (i + 1 < input.Count && (token.Text != ";" || parentheses != 0)) continue;
            var slice = new ConditionalOutputFragment(fragment.Condition, chunk.AsReadOnly(),
                fragment.IncludeInstance, fragment.MacroVersion);
            var expanded = GuardedExpansion.ExpandTracked(slice, macros, arena, cancellation, reads);
            yield return expanded;
            if (reads != null && reads.Valid && expanded.Status == GuardedAnalysisStatus.Accepted &&
                expanded.Alternatives.Count == 1 && ReferenceEquals(expanded.Alternatives[0].Condition, arena.True) &&
                (count += expanded.Alternatives[0].Tokens.Count) <= 8192)
            {
                var alt = expanded.Alternatives[0];
                parts.Add(new(alt.Tokens, alt.ExplicitlyUndefined));
            }
            else reads = null;
            chunk = new();
        }
        if (reads == null || bucket == null) yield break;
        cancellation.ThrowIfCancellationRequested();
        var result = new Entry(input, reads.Freeze(), parts.ToArray());
        lock (bucket)
        {
            if (bucket.Count == 2) bucket.RemoveAt(0);
            bucket.Add(result);
        }
    }
}
