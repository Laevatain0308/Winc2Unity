"""Rider-inspired Unity & C# completion enhancement for Winc."""
from __future__ import annotations

import re
from typing import Any

from hover import (
    AnnotationStore,
    _build_script_reference_url,
    _extract_enclosing_context,
    _extract_file_usings,
    format_winc_hover,
    parse_raw_hover,
)
from metadata import TypeIndex
from workspace import UnityWorkspace

# Curated high-frequency .NET BCL types for zero-cost auto-using completion.
_COMMON_BCL_TYPES: tuple[tuple[str, str, int], ...] = (
    ("StringBuilder", "System.Text", 7),
    ("Encoding", "System.Text", 7),
    ("Regex", "System.Text.RegularExpressions", 7),
    ("Match", "System.Text.RegularExpressions", 7),
    ("List", "System.Collections.Generic", 7),
    ("Dictionary", "System.Collections.Generic", 7),
    ("HashSet", "System.Collections.Generic", 7),
    ("Queue", "System.Collections.Generic", 7),
    ("Stack", "System.Collections.Generic", 7),
    ("LinkedList", "System.Collections.Generic", 7),
    ("SortedDictionary", "System.Collections.Generic", 7),
    ("SortedSet", "System.Collections.Generic", 7),
    ("KeyValuePair", "System.Collections.Generic", 22),
    ("IEnumerable", "System.Collections.Generic", 8),
    ("IList", "System.Collections.Generic", 8),
    ("IReadOnlyList", "System.Collections.Generic", 8),
    ("IReadOnlyDictionary", "System.Collections.Generic", 8),
    ("ICollection", "System.Collections.Generic", 8),
    ("IDictionary", "System.Collections.Generic", 8),
    ("IComparer", "System.Collections.Generic", 8),
    ("IEqualityComparer", "System.Collections.Generic", 8),
    ("IEnumerator", "System.Collections", 8),
    ("ArrayList", "System.Collections", 7),
    ("ConcurrentDictionary", "System.Collections.Concurrent", 7),
    ("ConcurrentQueue", "System.Collections.Concurrent", 7),
    ("Enumerable", "System.Linq", 7),
    ("Path", "System.IO", 7),
    ("File", "System.IO", 7),
    ("Directory", "System.IO", 7),
    ("FileInfo", "System.IO", 7),
    ("DirectoryInfo", "System.IO", 7),
    ("MemoryStream", "System.IO", 7),
    ("FileStream", "System.IO", 7),
    ("Stream", "System.IO", 7),
    ("StreamReader", "System.IO", 7),
    ("StreamWriter", "System.IO", 7),
    ("BinaryReader", "System.IO", 7),
    ("BinaryWriter", "System.IO", 7),
    ("StringReader", "System.IO", 7),
    ("StringWriter", "System.IO", 7),
    ("Task", "System.Threading.Tasks", 7),
    ("ValueTask", "System.Threading.Tasks", 22),
    ("CancellationToken", "System.Threading", 22),
    ("CancellationTokenSource", "System.Threading", 7),
    ("Interlocked", "System.Threading", 7),
    ("Thread", "System.Threading", 7),
    ("Stopwatch", "System.Diagnostics", 7),
    ("Debug", "System.Diagnostics", 7),
    ("Process", "System.Diagnostics", 7),
    ("CultureInfo", "System.Globalization", 7),
    ("NumberStyles", "System.Globalization", 13),
    ("MethodInfo", "System.Reflection", 7),
    ("FieldInfo", "System.Reflection", 7),
    ("PropertyInfo", "System.Reflection", 7),
    ("BindingFlags", "System.Reflection", 13),
    ("Assembly", "System.Reflection", 7),
    ("Marshal", "System.Runtime.InteropServices", 7),
    ("StructLayoutAttribute", "System.Runtime.InteropServices", 7),
    ("LayoutKind", "System.Runtime.InteropServices", 13),
    ("MethodImplAttribute", "System.Runtime.CompilerServices", 7),
    ("MethodImplOptions", "System.Runtime.CompilerServices", 13),
    ("Action", "System", 7),
    ("Func", "System", 7),
    ("Span", "System", 22),
    ("ReadOnlySpan", "System", 22),
    ("Memory", "System", 22),
    ("Guid", "System", 22),
    ("DateTime", "System", 22),
    ("TimeSpan", "System", 22),
    ("IDisposable", "System", 8),
    ("IComparable", "System", 8),
    ("IEquatable", "System", 8),
    ("SerializableAttribute", "System", 7),
    ("FlagsAttribute", "System", 7),
    ("ObsoleteAttribute", "System", 7),
    ("Exception", "System", 7),
    ("ArgumentException", "System", 7),
    ("ArgumentNullException", "System", 7),
    ("InvalidOperationException", "System", 7),
    ("NotImplementedException", "System", 7),
    ("Math", "System", 7),
    ("Array", "System", 7),
    ("Buffer", "System", 7),
    ("BitConverter", "System", 7),
    ("Convert", "System", 7),
    ("Environment", "System", 7),
    ("Random", "System", 7),
    ("Tuple", "System", 7),
    ("Uri", "System", 7),
    ("WeakReference", "System", 7),
)

_IDENT_TAIL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)$")
_CLASS_MEMBER_PREFIX_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|async|unsafe|new|extern)\s+)*"
    r"(?:(void|bool|IEnumerator)\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)?$"
)
_USING_LINE_RE = re.compile(r"^\s*using\s+[^=]+;\s*$")

# CompletionItemKind priorities
_LOCAL_HIGH_KINDS = frozenset({2, 3, 5, 6, 10, 21, 23})  # Method, Function, Field, Variable, Property, Constant, Event
_TYPE_KINDS = frozenset({7, 8, 13, 14, 15, 20, 22, 25})  # Class, Interface, Enum, Keyword, Snippet, EnumMember, Struct, TypeParam


def _camel_match_score(prefix: str, candidate: str) -> int | None:
    """Return lower-is-better score (0..99) if prefix matches candidate by prefix or CamelCase."""
    if not prefix:
        return 50
    p_low = prefix.lower()
    c_low = candidate.lower()
    if c_low == p_low:
        return 0
    if c_low.startswith(p_low):
        return 10 + min(len(candidate) - len(prefix), 40)
    # CamelCase initials match (e.g. "SRF" -> "ScriptableRendererFeature", "SB" -> "StringBuilder")
    capitals = "".join(ch for ch in candidate if ch.isupper()).lower()
    if capitals.startswith(p_low):
        return 30 + min(len(candidate), 40)
    # Ordered subsequence match on word boundaries (uppercase or after '_')
    pi = 0
    for i, ch in enumerate(candidate):
        if pi < len(p_low) and ch.lower() == p_low[pi]:
            if i == 0 or ch.isupper() or candidate[i - 1] == "_":
                pi += 1
    if pi == len(p_low):
        return 55 + min(len(candidate), 35)
    return None


def _compute_using_insertion(doc_text: str, namespace: str) -> dict[str, Any]:
    """Return an LSP TextEdit inserting `using <namespace>;` in the file's using block."""
    eol = "\r\n" if "\r\n" in doc_text else "\n"
    lines = doc_text.splitlines()
    last_using = -1
    first_code = 0
    for idx, ln in enumerate(lines):
        s = ln.strip()
        if not s or s.startswith("//") or s.startswith("#"):
            if last_using < 0:
                first_code = idx + 1
            continue
        if _USING_LINE_RE.match(ln):
            last_using = idx
        elif last_using >= 0:
            break
        else:
            first_code = idx
            break
    insert_line = (last_using + 1) if last_using >= 0 else first_code
    new_text = f"using {namespace};{eol}"
    if last_using < 0 and insert_line < len(lines) and lines[insert_line].strip():
        new_text += eol
    return {
        "range": {
            "start": {"line": insert_line, "character": 0},
            "end": {"line": insert_line, "character": 0},
        },
        "newText": new_text,
    }


def _is_class_body_scope(lines: list[str], line: int) -> bool:
    """Heuristic check: True when `line` sits directly inside a class/struct body (not a method)."""
    depth = 0
    type_depths: list[int] = []
    pending_type = False
    for idx in range(min(line, len(lines))):
        s = lines[idx].strip()
        if s.startswith("//") or s.startswith("/*") or s.startswith("*"):
            continue
        if re.match(
            r"^(?:(?:public|private|protected|internal|static|sealed|abstract|partial|readonly|ref)\s+)*"
            r"(?:class|struct|record)\s+[A-Za-z_]",
            s,
        ):
            pending_type = True
        cleaned = re.sub(r'"(?:\\.|[^"\\])*"', "", s)
        opens = cleaned.count("{")
        closes = cleaned.count("}")
        if opens and pending_type:
            type_depths.append(depth + 1)
            pending_type = False
        depth += opens - closes
        while type_depths and depth < type_depths[-1]:
            type_depths.pop()
    return bool(type_depths) and depth == type_depths[-1]


class CompletionEnhancer:
    """Augments csharp-ls completions with Unity messages, auto-using types, and ranking."""

    def __init__(
        self,
        workspace: UnityWorkspace,
        type_index: TypeIndex,
        core_managed_index: TypeIndex,
        annotations: AnnotationStore,
    ) -> None:
        self.workspace = workspace
        self.type_index = type_index
        self.core_managed_index = core_managed_index
        self.annotations = annotations
        self._bcl_entries = _COMMON_BCL_TYPES
        self._bucket_sig: tuple[int, int] = (-1, -1)
        self._buckets: dict[str, list[tuple[str, str, int]]] = {}

    def enhance(
        self,
        raw_result: Any,
        *,
        doc_text: str,
        line: int,
        character: int,
    ) -> Any:
        if raw_result is None:
            items: list[dict[str, Any]] = []
            is_incomplete = False
        elif isinstance(raw_result, list):
            items = list(raw_result)
            is_incomplete = False
        elif isinstance(raw_result, dict):
            items = list(raw_result.get("items") or [])
            is_incomplete = bool(raw_result.get("isIncomplete", False))
        else:
            return raw_result

        lines = doc_text.splitlines()
        cur_line = lines[line] if 0 <= line < len(lines) else ""
        # Convert UTF-16 character column to Python index safely
        raw_utf16 = cur_line.encode("utf-16-le")
        py_col = len(raw_utf16[: min(character * 2, len(raw_utf16))].decode("utf-16-le", "ignore"))
        before = cur_line[:py_col]

        # Skip enrichment inside line comments or string literals
        if "//" in before:
            return raw_result

        ident_m = _IDENT_TAIL_RE.search(before)
        prefix = ident_m.group(1) if ident_m else ""
        before_ident = before[: ident_m.start()] if ident_m else before
        is_member_access = before_ident.rstrip().endswith(".")

        # 1. Re-rank csharp-ls items for Rider-style relevance
        ranked = self._rerank_items(items, is_member_access=is_member_access)
        existing_labels = {
            (it.get("label") or "").split("<", 1)[0].split("(", 1)[0]
            for it in ranked
            if isinstance(it, dict)
        }

        # 2. Inject Unity lifecycle method snippets at class-body declaration scope
        extra_items: list[dict[str, Any]] = []
        if not is_member_access and _is_class_body_scope(lines, line):
            extra_items.extend(
                self._unity_lifecycle_items(lines, line, before, prefix, existing_labels)
            )

        # 3. Inject unimported auto-using types when typing an identifier (not after '.')
        capped_auto_using = False
        if (
            not is_member_access
            and len(prefix) >= 2
            and not before.lstrip().startswith(("using ", "namespace "))
        ):
            auto_items, capped_auto_using = self._unimported_type_items(
                doc_text, prefix, existing_labels
            )
            extra_items.extend(auto_items)

        merged = extra_items + ranked

        # 4. Optimize `isIncomplete` so Winc filters locally at 0 ms per keystroke whenever safe!
        if is_member_access:
            # Member access (e.g. `Mathf.`, `transform.`) already returns the full member set.
            final_incomplete = False
        elif not capped_auto_using and len(prefix) >= 2:
            # All matching local + unimported candidates are already in `merged`.
            final_incomplete = False
        elif len(prefix) <= 1:
            # 1-char prefix: allow Winc to refresh once user types 2nd char for auto-using types.
            final_incomplete = True
        else:
            final_incomplete = is_incomplete or capped_auto_using

        return {"isIncomplete": final_incomplete, "items": merged}

    def enhance_resolved_item(self, item: Any) -> Any:
        """Clean up csharp-ls completionItem/resolve documentation for Winc."""
        if not isinstance(item, dict):
            return item
        doc = item.get("documentation")
        if isinstance(doc, dict) and doc.get("kind") == "markdown":
            raw_md = doc.get("value", "")
        elif isinstance(doc, str):
            raw_md = doc
        else:
            return item
        if not raw_md.strip():
            return item
        parsed = parse_raw_hover(raw_md)
        if not parsed.summary and not parsed.params and not parsed.returns and not parsed.code:
            return item
        if parsed.code:
            cleaned = format_winc_hover(
                header_comment=None,
                attributes=[],
                declaration=parsed.code,
                summary=parsed.summary,
                params=parsed.params,
                returns=parsed.returns,
                extras=parsed.extras,
                links=[],
            )
        else:
            parts: list[str] = []
            if parsed.summary:
                parts.append(parsed.summary)
            detail_lines = [f"- {n} — {d}" for n, d in parsed.params if d]
            if parsed.returns:
                detail_lines.append(f"- Returns: {parsed.returns}")
            if detail_lines:
                parts.append("\n".join(detail_lines))
            cleaned = "\n\n---\n\n".join(parts)
        if not cleaned:
            return item
        out = dict(item)
        out["documentation"] = {"kind": "markdown", "value": cleaned}
        return out

    def _rerank_items(
        self, items: list[dict[str, Any]], *, is_member_access: bool
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            kind = item.get("kind")
            orig_sort = item.get("sortText") or item.get("label") or ""
            if is_member_access:
                tier = "0" if kind in _LOCAL_HIGH_KINDS or kind == 20 else "1"
            else:
                if kind in _LOCAL_HIGH_KINDS:
                    tier = "0"
                elif kind in _TYPE_KINDS:
                    tier = "1"
                elif kind == 9:  # Module / Namespace
                    tier = "3"
                else:
                    tier = "1"
            item["sortText"] = f"{tier}_{orig_sort}"
            out.append(item)
        return out

    def _unity_lifecycle_items(
        self,
        lines: list[str],
        line: int,
        before: str,
        prefix: str,
        existing_labels: set[str],
    ) -> list[dict[str, Any]]:
        cm = _CLASS_MEMBER_PREFIX_RE.match(before)
        if not cm:
            return []
        has_ret_kw = cm.group(1) is not None
        _, _, bases = _extract_enclosing_context(lines, line)
        if not bases:
            return []

        self.annotations._ensure_loaded()
        indent = before[: len(before) - len(before.lstrip())]
        results: list[dict[str, Any]] = []
        seen_names: set[str] = set()

        for base in bases:
            short_base = base.rsplit(".", 1)[-1]
            for ns in ("UnityEngine", "UnityEditor"):
                key_prefix = f"{ns}.{short_base}."
                for full_key, info in self.annotations._messages.items():
                    if not full_key.startswith(key_prefix):
                        continue
                    mname = full_key[len(key_prefix) :]
                    if mname in seen_names or mname in existing_labels:
                        continue
                    score = _camel_match_score(prefix, mname)
                    if score is None:
                        continue
                    seen_names.add(mname)
                    ret_t = info.get("ret", "void")
                    params_list = info.get("params") or []
                    params_str = ", ".join(params_list)
                    static_kw = "static " if info.get("static") else ""
                    if has_ret_kw:
                        insert_text = f"{mname}({params_str})\n{indent}{{\n{indent}    $0\n{indent}}}"
                    else:
                        insert_text = (
                            f"{static_kw}{ret_t} {mname}({params_str})\n"
                            f"{indent}{{\n{indent}    $0\n{indent}}}"
                        )
                    desc = info.get("description", "")
                    links = []
                    if info.get("docPage"):
                        sr = _build_script_reference_url(
                            self.workspace.unity_version_short, "", explicit_page=info["docPage"]
                        )
                        if sr:
                            links.append(sr)
                    doc_md = format_winc_hover(
                        header_comment=f"{ns}.{short_base} · Unity message",
                        attributes=[],
                        declaration=f"{static_kw}{ret_t} {mname}({params_str})",
                        summary=desc,
                        params=[],
                        returns="",
                        extras=[],
                        links=links,
                    )
                    results.append(
                        {
                            "label": mname,
                            "labelDetails": {
                                "detail": f"({params_str})",
                                "description": f"{short_base} message",
                            },
                            "kind": 2,
                            "detail": f"{static_kw}{ret_t} {mname}({params_str})",
                            "documentation": {"kind": "markdown", "value": doc_md},
                            "filterText": mname,
                            "sortText": f"0_0_{score:02d}_{mname}",
                            "insertText": insert_text,
                            "insertTextFormat": 2,
                            "data": {"_wincUnitySynthetic": True},
                        }
                    )
        results.sort(key=lambda x: x["sortText"])
        return results[:20]

    def _unimported_type_items(
        self,
        doc_text: str,
        prefix: str,
        existing_labels: set[str],
    ) -> tuple[list[dict[str, Any]], bool]:
        imported_ns, _ = _extract_file_usings(doc_text)
        imported_set = set(imported_ns)

        # Ensure ScriptAssemblies & CoreModule type indexes are populated lazily
        script_dlls = self.workspace.dll_map()
        if script_dlls:
            self.type_index._refresh(script_dlls)
        unity_dlls = self.workspace.reference_dlls(unity_only=True)
        core_dlls = {
            k: v
            for k, v in unity_dlls.items()
            if k in ("UnityEngine.CoreModule", "UnityEditor.CoreModule")
        }
        if core_dlls:
            self.core_managed_index._refresh(core_dlls)

        sig = (len(self.type_index._exact), len(self.core_managed_index._exact))
        if sig != self._bucket_sig:
            buckets: dict[str, list[tuple[str, str, int]]] = {}
            dedup: set[tuple[str, str]] = set()

            def add_bucket(short: str, ns: str, kind: int) -> None:
                if not ns or not short or short.startswith("_") or "+" in short:
                    return
                key = (short, ns)
                if key in dedup:
                    return
                dedup.add(key)
                buckets.setdefault(short[0].lower(), []).append((short, ns, kind))

            for short, ns, kind in self._bcl_entries:
                add_bucket(short, ns, kind)
            for full_name in self.core_managed_index._exact:
                if "." in full_name:
                    ns, raw_short = full_name.rsplit(".", 1)
                    add_bucket(raw_short.split("`", 1)[0], ns, 7)
            for full_name in self.type_index._exact:
                if "." in full_name:
                    ns, raw_short = full_name.rsplit(".", 1)
                    add_bucket(raw_short.split("`", 1)[0], ns, 7)
            self._buckets = buckets
            self._bucket_sig = sig

        matches: list[tuple[int, str, str, int]] = []
        for short, ns, kind in self._buckets.get(prefix[0].lower(), ()):
            if ns in imported_set or short in existing_labels:
                continue
            sc = _camel_match_score(prefix, short)
            if sc is not None:
                matches.append((sc, short, ns, kind))

        matches.sort(key=lambda t: (t[0], len(t[1]), t[1], t[2]))
        cap = 25
        capped = len(matches) > cap
        items: list[dict[str, Any]] = []
        using_edits: dict[str, dict[str, Any]] = {}

        for sc, short, ns, kind in matches[:cap]:
            edit = using_edits.get(ns)
            if edit is None:
                edit = _compute_using_insertion(doc_text, ns)
                using_edits[ns] = edit
            items.append(
                {
                    "label": short,
                    "labelDetails": {"description": ns},
                    "kind": kind,
                    "detail": f"{ns}.{short}",
                    "filterText": short,
                    "sortText": f"2_{sc:02d}_{short}_{ns}",
                    "insertText": short,
                    "additionalTextEdits": [edit],
                    "data": {"_wincUnitySynthetic": True},
                }
            )
        return items, capped
