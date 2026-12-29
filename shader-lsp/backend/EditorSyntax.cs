using System;
using System.Collections.Generic;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Threading;

namespace ShaderLab.Preprocessing;

// Only used by the editor model, after expansion and namespace projection.
// Keep origin data on private token copies, never on shared expansion slices.
public static class EditorSyntax
{
    public sealed record Info(MacroToken? Alias = null, string[]? Parameters = null, string[]? Arguments = null,
        string[]? Kinds = null, string[]? Specialization = null);
    private static readonly ConditionalWeakTable<MacroToken, Info> metadata = new();
    public static Info? Get(MacroToken? token) =>
        token != null && metadata.TryGetValue(token, out var info) ? info : null;

    private static MacroToken Copy(MacroToken t, string text, Info info)
    {
        var copy = new MacroToken(text, t.Uri, t.Span, t.Origins, t.SourceParts, t.LogicalSpan);
        metadata.Add(copy, info);
        return copy;
    }

    private static bool TypeList(IReadOnlyList<MacroToken> tokens, ref int i, List<string>? kinds,
        out string[] names)
    {
        names = Array.Empty<string>();
        if (i >= tokens.Count || tokens[i].Text != "<") return false;
        if (kinds != null && i+1 < tokens.Count && tokens[i+1].Text == ">") { i++; return true; }
        var types = new List<string>();
        while (++i < tokens.Count && types.Count < 16)
        {
            if (kinds != null)
            {
                if (tokens[i].Text is not ("typename" or "class" or "uint" or "int" or "bool")) return false;
                kinds.Add(tokens[i].Text);
                if (++i == tokens.Count || !MacroEnvironment.Identifier(tokens[i].Text)) return false;
                types.Add(tokens[i].Text);
            }
            else
            {
                bool negative = tokens[i].Text == "-";
                if (negative && ++i == tokens.Count) return false;
                string value = tokens[i].Text;
                if (negative && !uint.TryParse(value, out _)) return false;
                if (uint.TryParse(value.TrimEnd('u','U'), out uint n)) value = n.ToString();
                else if (!MacroEnvironment.Identifier(value)) return false;
                types.Add(negative ? "-" + value : value);
            }
            if (++i == tokens.Count) return false;
            if (tokens[i].Text == ">") { names = types.ToArray(); return true; }
            if (tokens[i].Text != ",") break;
        }
        return false;
    }

    private static readonly ConditionalWeakTable<GuardedPreprocessingResult, HashSet<string>> programTemplates = new();
    private static readonly ConditionalWeakTable<GuardedPreprocessingResult, Dictionary<string, (string Type, MacroToken Name)>> byProgram = new();
    public static IEnumerable<(string Type, MacroToken Name)> Aliases(GuardedPreprocessingResult input) =>
        byProgram.TryGetValue(input, out var aliases) ? aliases.Values : Enumerable.Empty<(string, MacroToken)>();

    // Canonicalize explicit constant dimensions to the same types the binder
    // assigns to float3 and float3x3, while preserving all identifier spans.
    private static IReadOnlyList<MacroToken> Normalize(IReadOnlyList<MacroToken> raw, CancellationToken token)
    {
        List<MacroToken>? result = null;
        for (int j = 0; j < raw.Count; j++)
        {
            if ((j & 1023) == 0) token.ThrowIfCancellationRequested();
            var t = raw[j];
            bool matrix = t.Text == "matrix";
            int end = j + (matrix ? 7 : 5);
            static bool Dim(string text) => text.Length == 1 && text[0] is >= '1' and <= '4';
            if ((matrix || t.Text == "vector") && end < raw.Count && raw[j+1].Text == "<" &&
                raw[j+2].Text is "float" or "half" or "int" or "uint" or "bool" or "double" or "min16float" &&
                raw[j+3].Text == "," && Dim(raw[j+4].Text) && raw[end].Text == ">" &&
                (!matrix || raw[j+5].Text == "," && Dim(raw[j+6].Text)))
            {
                result ??= raw.Take(j).ToList();
                var name = raw[j+2].Text + raw[j+4].Text + (matrix ? "x" + raw[j+6].Text : "");
                result.Add(Copy(t, name, new Info()));
                j = end;
            }
            else if (t.Text == "=" && j + 1 < raw.Count && raw[j+1].Text == ";" && j > 0 &&
                MacroEnvironment.Identifier(raw[j-1].Text))
            {
                // A missing initializer would otherwise discard the entire
                // surrounding function. Do not invent an expression or a type.
                result ??= raw.Take(j).ToList();
            }
            else result?.Add(t);
        }
        return result ?? raw;
    }

    // Replay a contiguous tail of functions with its original include instance
    // and macro version. Refuse changes to directives, source inclusion,
    // or lexical boundaries. Full preprocessing is always the fallback.
    public static GuardedPreprocessingResult? RewriteFunctions(GuardedPreprocessingResult old,
        string uri, ShaderLab.Text.TextSnapshot before, ShaderLab.Text.TextSnapshot after,
        int start, int last, CancellationToken token, out IReadOnlyList<GuardedStructuralDeclaration>? functions)
    {
        functions = null;
        int end = last + after.Length - before.Length;
        if (end <= start || end > after.Length || end-start > 65536 || last > before.Length ||
            before.Text[last-1] != '}' || after.Text[end-1] != '}' ||
            !before.Text.AsSpan(last).SequenceEqual(after.Text.AsSpan(end))) return null;
        var suffix = after.Text.AsSpan(end).Trim();
        if (!suffix.IsEmpty)
        {
            if (!suffix.StartsWith("#endif")) return null;
            var comment = suffix[6..].TrimStart();
            if (!comment.IsEmpty && (!comment.StartsWith("//") || comment.ContainsAny('\n', '\r', '\\'))) return null;
        }
        if (before.Text.AsSpan(start,last-start).ContainsAny("#\\") ||
            after.Text.AsSpan(start,end-start).ContainsAny("#\\") ||
            after.Text.Contains("__LINE__", StringComparison.Ordinal)) return null;
        ConditionalOutputFragment? found = null;
        int first = -1;
        foreach (var f in old.Output.Fragments)
        {
            token.ThrowIfCancellationRequested();
            if (f.Tokens.Count == 0 || f.Tokens[0].Uri != uri || f.Tokens[^1].Span.End <= start) continue;
            if (found != null || !ReferenceEquals(f.Condition, old.Conditions.True) ||
                f.Tokens[^1].Span.End != last) return null;
            found = f;
            for (int i=0; i<f.Tokens.Count; i++)
                if (f.Tokens[i].Span.Start == start) {first=i; break;}
        }
        if (found == null || first < 0) return null;
        var lex = new MacroEnvironment().Process(new ShaderLab.Syntax.Hlsl.HlslSource(after,
            new ShaderLab.Text.TextSpan(start, end-start)), uri, token);
        if (lex.Limitations.Count != 0 || lex.Tokens.Count == 0 || lex.Tokens[^1].Span.End != end) return null;
        var output = old.Output.Replace(found, found.Tokens.Take(first).Concat(lex.Tokens).ToArray());
        if (output == null) return null;
        GuardedPreprocessingResult View(ConditionalOutput data) => new(old.Conditions, old.Macros, data, new())
            { Status = old.Status, CleanDomain = old.CleanDomain, ProjectionStatus = old.ProjectionStatus,
              HasDefinitionProjection = old.HasDefinitionProjection, Failures = old.Failures, DependencyGaps = old.DependencyGaps };
        var isolated = new ConditionalOutput(old.Conditions);
        isolated.Append(found.Condition, lex.Tokens, found.IncludeInstance, token, found.MacroVersion);
        var partial = View(isolated);
        var parsed = GuardedStructure.Build(partial, token);
        if (parsed.Status != GuardedAnalysisStatus.Accepted || parsed.Scopes.Count != 0) return null;
        var list = parsed.Declarations.ToList();
        NamespaceProjection.Apply(new(), list, token);
        var result = View(output);
        if (byProgram.TryGetValue(old, out var aliases))
        {
            if (lex.Tokens.Any(t => aliases.ContainsKey(t.Text))) return null;
            byProgram.Add(result, aliases);
        }
        // A body can refer to declarations outside the re-expanded range.
        // Preserve the original lowering context without mutating its tables.
        if (programTemplates.TryGetValue(old, out var templates))
            programTemplates.Add(result, templates);
        Apply(list, partial, token, templates);
        functions = list;
        return result;
    }

    internal static void Apply(List<GuardedStructuralDeclaration> declarations,
        GuardedPreprocessingResult input, CancellationToken token, HashSet<string>? inherited = null)
    {
        var aliases = new Dictionary<string, (string Type, MacroToken Name)>(StringComparer.Ordinal);
        var templates = inherited == null ? new HashSet<string>(StringComparer.Ordinal) : new HashSet<string>(inherited, StringComparer.Ordinal);
        string Resolve(string name) => aliases.TryGetValue(name, out var alias) ? alias.Type : name;
        for (int i = 0; i < declarations.Count; i++)
        {
            token.ThrowIfCancellationRequested();
            var decl = declarations[i];
            if (decl.Tokens.Count == 0 || !ReferenceEquals(decl.Condition, input.Conditions.True)) continue;
            var raw = Normalize(decl.Tokens, token);
            if (!ReferenceEquals(raw, decl.Tokens))
                declarations[i] = new GuardedStructuralDeclaration(decl.Ordinal, decl.Scope, decl.Condition,
                    raw, decl.IncludeInstance);
            if (decl.Scope < 0 && raw[^1].Text == ";")
            {
                if (raw.Count == 4 && raw[0].Text == "typedef" ||
                    raw.Count == 5 && raw[0].Text == "using" && raw[2].Text == "=")
                {
                    var name = raw[raw.Count == 4 ? 2 : 1];
                    var underlying = raw[raw.Count == 4 ? 1 : 3].Text;
                    if (MacroEnvironment.Identifier(name.Text) && MacroEnvironment.Identifier(underlying))
                        aliases[name.Text] = (Resolve(underlying), name);
                    continue;
                }
            }
            int begin = 0, function = -1, specializationEnd = -1;
            List<string>? kinds = null;
            string[]? specialization = null;
            string[] parameters = Array.Empty<string>();
            if (raw[0].Text == "template")
            {
                int end = 1;
                kinds = new();
                if (!TypeList(raw, ref end, kinds, out parameters)) continue;
                begin = end + 1;
                for (int k = begin + 1; k + 1 < raw.Count; k++)
                {
                    if (parameters.Length > 0 && raw[k+1].Text == "(") { function = k; break; }
                    int last = k+1;
                    if (parameters.Length == 0 && TypeList(raw, ref last, null, out var args) &&
                        last+1 < raw.Count && raw[last+1].Text == "(")
                    {
                        specialization = args.Select(Resolve).ToArray();
                        specializationEnd = last;
                        function = k;
                        break;
                    }
                }
                if (function < 0) continue;
                templates.Add(raw[function].Text);
            }
            if (aliases.Count == 0 && templates.Count == 0) continue;
            List<MacroToken>? lowered = begin > 0 ? new() : null;
            for (int j = begin; j < raw.Count; j++)
            {
                var t = raw[j];
                int end = j + 1;
                MacroToken? replacement = null;
                if (j == function)
                    replacement = Copy(t, t.Text, new Info(Parameters: parameters, Kinds: kinds?.ToArray(), Specialization: specialization));
                else if (templates.Contains(t.Text) && TypeList(raw, ref end, null, out var types) &&
                    end + 1 < raw.Count && raw[end+1].Text == "(")
                    replacement = Copy(t, t.Text, new Info(Arguments: types.Select(Resolve).ToArray()));
                else if (aliases.TryGetValue(t.Text, out var a) && !parameters.Contains(t.Text) &&
                    (j == 0 || raw[j-1].Text != ".") && j + 1 < raw.Count &&
                    (MacroEnvironment.Identifier(raw[j+1].Text) || raw[j+1].Text is "(" or ")" or ">" or ","))
                    replacement = Copy(t, a.Type, new Info(Alias: a.Name));
                if (replacement == null) { lowered?.Add(t); continue; }
                lowered ??= raw.Take(j).ToList();
                lowered.Add(replacement);
                if (j == function && specializationEnd > j) j = specializationEnd;
                else if (Get(replacement)?.Arguments != null) j = end;
            }
            if (lowered != null)
                declarations[i] = new GuardedStructuralDeclaration(decl.Ordinal, decl.Scope, decl.Condition,
                    lowered, decl.IncludeInstance);
        }
        if (templates.Count > 0) programTemplates.AddOrUpdate(input, templates);
        if (aliases.Count > 0) byProgram.AddOrUpdate(input, aliases);
    }
}
