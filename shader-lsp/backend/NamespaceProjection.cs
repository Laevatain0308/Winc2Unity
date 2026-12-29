using System;
using System.Collections.Generic;
using System.Linq;
using System.Threading;

namespace ShaderLab.Preprocessing;

// Lower qualified names only after macro expansion. Keep physical spans
// on the terminal identifier, so locations always refer to the original text.
public static class NamespaceProjection
{
    private const string Prefix = "__winc_ns_";
    private static string Encode(string part) => part.Replace("_", "_0");
    public static string Display(string name) => name.StartsWith(Prefix, StringComparison.Ordinal)
        ? name.Substring(Prefix.Length).Replace("_1", "::").Replace("_0", "_") : name;

    internal static void Apply(List<GuardedScopeRecord> scopes,
        List<GuardedStructuralDeclaration> declarations, CancellationToken cancel)
    {
        var prefixes = new string[scopes.Count];
        var names = new HashSet<string>(StringComparer.Ordinal);
        foreach (var s in scopes)
        {
            cancel.ThrowIfCancellationRequested();
            string parent = s.Parent < 0 ? "" : prefixes[s.Parent];
            prefixes[s.Id] = parent;
            if (s.Kind == "namespace")
            {
                if (s.Header.Count != 3 || !MacroEnvironment.Identifier(s.Header[1].Text))
                    throw new GuardedAnalysisException(GuardedAnalysisStatus.Unsupported, "Unsupported namespace header.");
                prefixes[s.Id] = parent + Encode(s.Header[1].Text) + "_1";
            }
            else if (parent.Length != 0 && s.Kind == "struct")
                names.Add(parent + Encode(s.Header[1].Text));
        }

        // Collect namespace-scope declarators before rewriting uses, including
        // forward calls. Ignore annotations and constructor calls in initializers.
        foreach (var d in declarations)
        {
            if (d.Scope < 0 || scopes[d.Scope].Kind != "namespace") continue;
            var raw = d.Tokens;
            int brackets = raw.Count > 0 && raw[0].Text == "[" ? 1 : 0;
            for (int j = 1; j < raw.Count; j++)
            {
                if (raw[j].Text == "]") { brackets--; continue; }
                if (raw[j].Text == "[") brackets++;
                if (brackets != 0 || raw[j].Text is not ("(" or ";" or "=" or ":")) continue;
                if (MacroEnvironment.Identifier(raw[j-1].Text)) names.Add(prefixes[d.Scope] + Encode(raw[j-1].Text));
                break;
            }
        }

        static MacroToken Rename(MacroToken token, string name) =>
            new(Prefix + name, token.Uri, token.Span, token.Origins, token.SourceParts, token.LogicalSpan);
        int Outer(int scope) => scope >= 0 && scopes[scope].Kind == "namespace" ? -1 : scope;
        for (int i = 0; i < scopes.Count; i++)
        {
            var s = scopes[i];
            if (s.Kind != "struct" || prefixes[i].Length == 0) continue;
            var header = s.Header.ToArray();
            header[1] = Rename(header[1], prefixes[i] + Encode(header[1].Text));
            scopes[i] = new GuardedScopeRecord(i, Outer(s.Parent), s.Kind, header,
                s.IncludeInstance, s.Condition, s.Ordinal) { Closing = s.Closing };
        }
        for (int i = 0; i < declarations.Count; i++)
        {
            cancel.ThrowIfCancellationRequested();
            var d = declarations[i];
            var raw = d.Tokens;
            string current = d.Scope < 0 ? "" : prefixes[d.Scope];
            List<MacroToken>? tokens = null;
            for (int j = 0; j < raw.Count; j++)
            {
                var t = raw[j];
                if (j + 2 < raw.Count && raw[j + 1].Text == "::")
                {
                    tokens ??= raw.Take(j).ToList();
                    var parts = new List<string> { t.Text };
                    while (j + 2 < raw.Count && raw[j + 1].Text == "::")
                    {
                        j += 2;
                        parts.Add(raw[j].Text);
                    }
                    tokens.Add(Rename(raw[j], string.Join("_1", parts.Select(Encode))));
                }
                else if (current.Length > 0 && names.Contains(current + Encode(t.Text)) && (j == 0 || raw[j-1].Text != "."))
                {
                    tokens ??= raw.Take(j).ToList();
                    tokens.Add(Rename(t, current + Encode(t.Text)));
                }
                else tokens?.Add(t);
            }
            if (tokens != null || Outer(d.Scope) != d.Scope)
                declarations[i] = new GuardedStructuralDeclaration(d.Ordinal, Outer(d.Scope), d.Condition,
                    tokens ?? raw, d.IncludeInstance);
        }
    }
}
