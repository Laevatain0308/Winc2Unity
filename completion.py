"""Rider-style Unity & C# completion enhancement for Winc."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
from typing import Any

from completion_context import SelectionHistory, call_snippet, postfix_items
from hover import (
    AnnotationStore,
    _build_script_reference_url,
    _extract_enclosing_context,
    _extract_file_usings,
    format_winc_hover,
    parse_raw_hover,
)
from metadata import ClrTypeInfo, TypeIndex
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

# Universal System.Object / ValueType methods that Rider always demotes to the bottom.
_NUMERIC_CASTS = frozenset("byte char decimal double float int long sbyte short uint ulong ushort".split())
_TYPE_KINDS = frozenset({7, 8, 13, 22})  # Class, interface, enum, struct
_FILE_IDENTIFIER = re.compile(r'//[^\n]*|/\*.*?\*/|@"(?:""|[^"])*"|"(?:\\.|[^"\\\n])*"|\b([A-Za-z_]\w*)\b', re.S)

_OBJECT_METHODS: dict[str, tuple[str, str]] = {
    "Equals": ("(object obj)", "bool"),
    "GetHashCode": ("()", "int"),
    "GetType": ("()", "Type"),
    "ToString": ("()", "string"),
    "ReferenceEquals": ("(object objA, object objB)", "bool"),
    "MemberwiseClone": ("()", "object"),
    "Finalize": ("()", "void"),
}

_IDENT_TAIL_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)$")
_RECEIVER_CHAIN_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*)*)\s*\.\s*$")
_CLASS_MEMBER_PREFIX_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|async|unsafe|new|extern)\s+)*"
    r"(?:(void|bool|IEnumerator)\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)?$"
)
_USING_LINE_RE = re.compile(r"^\s*using\s+[^=]+;\s*$")
_PARAM_DECL_RE = re.compile(
    r"(?:(?:ref|out|in|params|this)\s+)*"
    r"(?P<type>[A-Za-z_][A-Za-z0-9_<>,.\[\]?]*)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
)
_FIELD_OR_PROP_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|readonly|const|volatile|new|override|virtual|abstract|sealed|required)\s+)*"
    r"(?P<type>[A-Za-z_][A-Za-z0-9_<>,.\[\]?]+)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:=|;|=>|\{)"
)
_METHOD_DECL_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|internal|static|virtual|override|abstract|sealed|extern|unsafe|async|new|partial)\s+)*"
    r"(?P<ret>[A-Za-z_][A-Za-z0-9_<>,.\[\]?]+)\s+"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]+>)?\s*\((?P<params>[^)]*)\)"
)
_LOCAL_VAR_NEW_RE = re.compile(
    r"\bvar\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*new\s+(?P<type>[A-Za-z_][A-Za-z0-9_<>.]*)"
)
_LOCAL_TYPED_RE = re.compile(
    r"^\s*(?:(?:ref|const|using)\s+)*(?P<type>[A-Za-z_][A-Za-z0-9_<>,.\[\]?]+)\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(?:=|;)"
)
_CS_CONTROL_KEYWORDS = frozenset(
    {"return", "throw", "if", "else", "for", "foreach", "while", "switch", "case", "new", "await", "yield", "using", "var", "class", "struct", "enum", "interface", "namespace", "public", "private", "protected", "internal"}
)


@dataclass
class _DocContext:
    lines: list[str]
    identifiers: set[str]
    usings: list[str]
    static_types: list[str]
    class_members: dict[str, tuple[str, str]]  # name -> (detail_suffix, type_desc)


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
    capitals = "".join(ch for ch in candidate if ch.isupper()).lower()
    if capitals.startswith(p_low):
        return 30 + min(len(candidate), 40)
    pi = 0
    for i, ch in enumerate(candidate):
        if pi < len(p_low) and ch.lower() == p_low[pi]:
            if i == 0 or ch.isupper() or candidate[i - 1] == "_":
                pi += 1
    if pi == len(p_low):
        return 55 + min(len(candidate), 35)
    return None


def _is_subsequence(prefix_low: str, text: str) -> bool:
    """True iff every char in `prefix_low` appears in `text` (case-insensitive) in order."""
    if not prefix_low:
        return True
    t_low = text.lower()
    pos = 0
    for ch in prefix_low:
        idx = t_low.find(ch, pos)
        if idx < 0:
            return False
        pos = idx + 1
    return True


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
    """True when `line` sits directly inside a class/struct body (not inside a method body)."""
    depth = 0
    type_depths: list[int] = []
    pending_type = False
    for idx in range(min(line, len(lines))):
        s = lines[idx].strip()
        if not s or s.startswith("//") or s.startswith("/*") or s.startswith("*"):
            continue
        if (
            "class " in s or "struct " in s or "record " in s
        ) and re.match(
            r"^(?:(?:public|private|protected|internal|static|sealed|abstract|partial|readonly|ref)\s+)*"
            r"(?:class|struct|record)\s+[A-Za-z_]",
            s,
        ):
            pending_type = True
        if "{" in s or "}" in s:
            cleaned = re.sub(r'"(?:\\.|[^"\\])*"', "", s) if '"' in s else s
            opens = cleaned.count("{")
            closes = cleaned.count("}")
            if opens and pending_type:
                type_depths.append(depth + 1)
                pending_type = False
            depth += opens - closes
            while type_depths and depth < type_depths[-1]:
                type_depths.pop()
    return bool(type_depths) and depth == type_depths[-1]


def _extract_class_members(lines: list[str]) -> dict[str, tuple[str, str]]:
    """Extract fields, properties, and methods declared in `lines` -> {name: (suffix, type)}."""
    members: dict[str, tuple[str, str]] = {}
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("//") or s.startswith("[") or s.startswith("using "):
            continue
        mm = _METHOD_DECL_RE.match(s)
        if mm:
            ret = mm.group("ret")
            if ret not in _CS_CONTROL_KEYWORDS:
                name = mm.group("name")
                params = re.sub(r"\s+", " ", mm.group("params")).strip()
                members[name] = (f"({params})", ret)
                continue
        fm = _FIELD_OR_PROP_DECL_RE.match(s)
        if fm:
            ftype = fm.group("type")
            if ftype not in _CS_CONTROL_KEYWORDS:
                members[fm.group("name")] = ("", ftype)
    return members


def _extract_local_scope_types(lines: list[str], line: int) -> dict[str, str]:
    """Extract parameter and local variable types visible above `line` in the enclosing method."""
    locals_map: dict[str, str] = {}
    # Walk backward from `line` to find enclosing method signature (bounded scan <= 120 lines).
    start = max(0, line - 120)
    method_line = start
    for idx in range(min(line, len(lines) - 1), start - 1, -1):
        s = lines[idx].strip()
        mm = _METHOD_DECL_RE.match(s)
        if mm and mm.group("ret") not in _CS_CONTROL_KEYWORDS:
            params_raw = mm.group("params")
            for part in params_raw.split(","):
                pm = _PARAM_DECL_RE.search(part.strip())
                if pm and pm.group("type") not in _CS_CONTROL_KEYWORDS:
                    locals_map[pm.group("name")] = pm.group("type")
            method_line = idx + 1
            break

    for idx in range(method_line, min(line, len(lines))):
        s = lines[idx].strip()
        if not s or s.startswith("//"):
            continue
        vn = _LOCAL_VAR_NEW_RE.search(s)
        if vn:
            locals_map[vn.group("name")] = vn.group("type")
            continue
        lt = _LOCAL_TYPED_RE.match(s)
        if lt and lt.group("type") not in _CS_CONTROL_KEYWORDS:
            locals_map[lt.group("name")] = lt.group("type")
    return locals_map


def _set_label_details(item: dict[str, Any], suffix: str = "", desc: str = "") -> None:
    if not suffix and not desc:
        return
    ld = dict(item.get("labelDetails") or {})
    if suffix and not ld.get("detail"):
        ld["detail"] = suffix
    if desc and not ld.get("description"):
        ld["description"] = desc
    if ld:
        item["labelDetails"] = ld


class CompletionEnhancer:
    """Rider-style completion enhancer: ranking, member types, Unity messages, auto-using."""

    def __init__(
        self,
        workspace: UnityWorkspace,
        type_index: TypeIndex,
        core_managed_index: TypeIndex,
        annotations: AnnotationStore,
    ) -> None:
        self.history = SelectionHistory()
        self.snippets = False
        self.workspace = workspace
        self.type_index = type_index
        self.core_managed_index = core_managed_index
        self.annotations = annotations
        self._bcl_entries = _COMMON_BCL_TYPES
        self._bucket_sig: tuple[int, int] = (-1, -1)
        self._buckets: dict[str, list[tuple[str, str, int]]] = {}
        self._doc_ctx_cache: OrderedDict[tuple[str, int, str], _DocContext] = OrderedDict()

    def forget_document(self, uri: str) -> None:
        for key in list(self._doc_ctx_cache):
            if key[0] == uri:
                self._doc_ctx_cache.pop(key, None)

    def warm_indexes(self) -> None:
        """Warm ScriptAssemblies + CoreModule type indexes once on a background thread."""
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
        self._ensure_buckets()

    def _get_doc_context(self, doc_uri: str, doc_version: int, doc_text: str) -> _DocContext:
        key = (doc_uri, doc_version, doc_text)
        cached = self._doc_ctx_cache.get(key) if doc_uri else None
        if cached is not None:
            return cached
        lines = doc_text.splitlines()
        usings, static_types = _extract_file_usings(doc_text)
        ctx = _DocContext(
            lines=lines,
            identifiers={m[1] for m in _FILE_IDENTIFIER.finditer(doc_text) if m[1]},
            usings=usings,
            static_types=static_types,
            class_members=_extract_class_members(lines),
        )
        if doc_uri:
            self._doc_ctx_cache[key] = ctx
            if len(self._doc_ctx_cache) > 16:
                self._doc_ctx_cache.popitem(last=False)
        return ctx

    def _resolve_clr_type(self, type_name: str, lookup_ns: list[str]) -> ClrTypeInfo | None:
        clean = type_name.replace("ref ", "").rstrip("?").split("<", 1)[0].strip()
        if not clean:
            return None
        script_dlls = self.workspace.dll_map()
        hits = self.type_index.resolve_short_name(clean, lookup_ns, script_dlls)
        if hits:
            full, _asm, dll = hits[0]
            return self.type_index.get_type_info(dll, full)

        unity_dlls = self.workspace.reference_dlls(unity_only=True)
        core_dlls = {
            k: v
            for k, v in unity_dlls.items()
            if k in ("UnityEngine.CoreModule", "UnityEditor.CoreModule")
        }
        if core_dlls:
            hits = self.core_managed_index.resolve_short_name(clean, lookup_ns, core_dlls)
            if hits:
                full, _asm, dll = hits[0]
                return self.core_managed_index.get_type_info(dll, full)
        return None

    def _resolve_receiver_clr(
        self,
        chain_expr: str,
        locals_map: dict[str, str],
        class_members: dict[str, tuple[str, str]],
        lookup_ns: list[str],
    ) -> tuple[str, ClrTypeInfo | None]:
        parts = [p.strip() for p in chain_expr.split(".") if p.strip()]
        if not parts:
            return "", None
        head = parts[0]
        cur_type: str | None = locals_map.get(head)
        if cur_type is None and head in class_members:
            cur_type = class_members[head][1]
        if cur_type is None:
            # Static type / enum receiver (e.g. Mathf, CameraType, RenderPassEvent)
            cur_type = head

        clr = self._resolve_clr_type(cur_type, lookup_ns)
        for seg in parts[1:]:
            if clr is None:
                return "", None
            next_type = clr.member_type(seg)
            if not next_type:
                return "", None
            cur_type = next_type.replace("ref ", "")
            clr = self._resolve_clr_type(cur_type, lookup_ns)
        return cur_type, clr

    def enhance(
        self,
        raw_result: Any,
        *,
        doc_text: str,
        line: int,
        character: int,
        doc_uri: str = "",
        doc_version: int = 0,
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

        ctx = self._get_doc_context(doc_uri, doc_version, doc_text)
        lines = ctx.lines
        cur_line = lines[line] if 0 <= line < len(lines) else ""
        raw_utf16 = cur_line.encode("utf-16-le")
        py_col = len(raw_utf16[: min(character * 2, len(raw_utf16))].decode("utf-16-le", "ignore"))
        before = cur_line[:py_col]

        if "//" in before:
            return raw_result

        ident_m = _IDENT_TAIL_RE.search(before)
        prefix = ident_m.group(1) if ident_m else ""
        before_ident = before[: ident_m.start()] if ident_m else before
        is_member_access = before_ident.rstrip().endswith(".")

        locals_map = _extract_local_scope_types(lines, line)
        lookup_ns = ctx.usings + ctx.static_types

        # Prune impossible non-matches on huge identifier lists (40x smaller JSON, 100% recall!)
        if not is_member_access and prefix and len(items) > 120:
            p_low = prefix.lower()
            items = [
                it
                for it in items
                if isinstance(it, dict)
                and _is_subsequence(p_low, it.get("filterText") or it.get("label") or "")
            ]

        receiver_clr: ClrTypeInfo | None = None
        receiver_type = ""
        rm = None
        if is_member_access:
            rm = _RECEIVER_CHAIN_RE.search(before_ident)
            if rm:
                receiver_type, receiver_clr = self._resolve_receiver_clr(
                    rm.group(1), locals_map, ctx.class_members, lookup_ns
                )

        # 1. Re-rank and annotate existing candidates.
        ranked = self._rerank_and_annotate(
            items,
            is_member_access=is_member_access,
            receiver_clr=receiver_clr,
            locals_map=locals_map,
            class_members=ctx.class_members,
            identifiers=ctx.identifiers,
        )
        existing_labels = {
            (it.get("label") or "").split("<", 1)[0].split("(", 1)[0]
            for it in ranked
        }

        right = cur_line[py_col:]
        method_line = next((i for i in range(line - 1, max(-1, line - 121), -1)
                            if _METHOD_DECL_RE.match(lines[i].strip())), -1)
        expr = rm.group(1) if rm else ""
        scope = (("member", receiver_clr.full_name if receiver_clr else (doc_uri, receiver_type or expr))
                 if is_member_access else ("local", doc_uri, lines[method_line] if method_line >= 0 else ""))
        recent = self.history.offer(doc_uri, doc_version, line, before_ident, right, prefix, scope, ranked)
        # Only count references in the method body, excluding the declaration and comments.
        used = {m[1]: m.start() for m in _FILE_IDENTIFIER.finditer(
            "\n".join(lines[method_line + 1:line])) if m[1] in locals_map} if method_line >= 0 else {}
        expected = re.search(r"(?:^|\s)(?:(\w+)\s+)?(\w+)\s*=\s*$", before_ident)
        target = (expected[1] or locals_map.get(expected[2])) if expected else None
        for item in ranked:
            name = item["label"]
            kind = item.get("kind")
            if target and target != "var" and kind == 6 and locals_map.get(name) == target:
                item["sortText"] = "!0" + item["sortText"]
            elif name == recent and kind in (2, 3, 5, 6, 10, 20, 21):
                item["sortText"] = "!1" + item["sortText"]
            elif kind == 6 and name in used:
                item["sortText"] = f"!2{99999999-used[name]:08d}" + item["sortText"]
            if self.snippets and kind in (2, 3):
                call_snippet(item, before_ident, right)

        # 2. Inject Unity lifecycle method snippets at class-body declaration scope
        extra_items: list[dict[str, Any]] = []
        if not is_member_access and _is_class_body_scope(lines, line):
            extra_items.extend(
                self._unity_lifecycle_items(lines, line, before, prefix, existing_labels)
            )

        if self.snippets and rm and receiver_type and ranked and method_line >= 0 and not _is_class_body_scope(lines, line):
            head = expr.split(".")[0].strip()
            left = before_ident[:rm.start()]
            if (head in locals_map or head in ctx.class_members and not ctx.class_members[head][0]) and (
                    (not left.strip() and not right.strip()) or
                    re.fullmatch(r"\s*if\s*\(\s*", left) and right.strip() == ")"):
                # Roslyn can emit bare keyword placeholders as properties (e.g. bool.if).
                placeholders = {it["label"] for it in ranked
                                if it.get("kind") == 10 and it["label"] in ("if", "while", "do", "foreach")
                                and it.get("insertText") == it["label"] and not it.get("textEdit")
                                and not it.get("additionalTextEdits") and not it.get("command")}
                templates = postfix_items(
                    expr, receiver_type, receiver_clr, line, len(left.encode("utf-16-le")) // 2,
                    character, not left.strip(), existing_labels - placeholders)
                replaced = placeholders.intersection(t["label"] for t in templates)
                ranked = [it for it in ranked if it["label"] not in replaced]
                extra_items.extend(templates)

        # 3. Inject unimported auto-using types when typing an identifier (not after '.')
        capped_auto_using = False
        if (
            not is_member_access
            and len(prefix) >= 2
            and not before.lstrip().startswith(("using ", "namespace "))
        ):
            auto_items, capped_auto_using = self._unimported_type_items(
                doc_text, ctx.usings, prefix, existing_labels
            )
            extra_items.extend(auto_items)

        merged = extra_items + ranked

        # Winc scores literal prefixes before sortText and caps the list at 128.
        # In crowded lists preserve a typed keyword abbreviation
        # (e.g. ren → return) as a search alias. Never alter the inserted text.
        if not is_member_access and len(prefix) >= 3 and len(merged) > 128:
            query = prefix.lower()
            for it in ranked:
                if it.get("kind") != 14:
                    continue
                word = it["label"]
                if word.startswith(query[:2]) and not word.startswith(query) and _is_subsequence(query, word):
                    it["filterText"] = prefix + " " + (it.get("filterText") or word)

        # 4. Optimize `isIncomplete` so Winc filters locally at 0 ms per keystroke whenever safe!
        if is_member_access:
            final_incomplete = False
        elif len(prefix) >= 3 or (not capped_auto_using and len(prefix) >= 2):
            final_incomplete = False
        elif len(prefix) <= 1:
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

    def _rerank_and_annotate(
        self,
        items: list[dict[str, Any]],
        *,
        is_member_access: bool,
        receiver_clr: ClrTypeInfo | None,
        locals_map: dict[str, str],
        class_members: dict[str, tuple[str, str]],
        identifiers: set[str],
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            label = item.get("label") or ""
            base_name = label.split("<", 1)[0].split("(", 1)[0]
            kind = item.get("kind")
            is_obj_method = base_name in _OBJECT_METHODS and kind in (2, 3)

            if is_member_access:
                # Roslyn exposes numeric conversions as Property, even on enum instances.
                if kind == 10 and label in _NUMERIC_CASTS and not (item.get("insertText") or "").startswith("@"):
                    tier = "5"
                elif is_obj_method:
                    tier = "4"
                    suffix, desc = _OBJECT_METHODS[base_name]
                    _set_label_details(item, suffix=suffix, desc=desc)
                else:
                    if kind in (5, 10, 20, 21):  # Field, Property, EnumMember, Constant
                        tier = "0"
                    elif kind in (2, 3, 23):  # Method, Function, Event
                        tier = "1"
                    else:
                        tier = "2"
                    if receiver_clr is not None:
                        self._annotate_from_clr(item, receiver_clr, base_name, kind)
            else:
                # Rider identifier order: locals/params -> own fields/props -> own methods -> keywords/types -> auto-using -> Object/namespaces
                if is_obj_method:
                    tier = "5"
                    suffix, desc = _OBJECT_METHODS[base_name]
                    _set_label_details(item, suffix=suffix, desc=desc)
                elif kind == 6 or base_name in locals_map:  # Local variable / parameter
                    tier = "0"
                    if base_name in locals_map:
                        _set_label_details(item, desc=locals_map[base_name])
                elif kind in (5, 10, 21):  # Field, Property, Constant
                    tier = "1"
                    if base_name in class_members:
                        _set_label_details(item, desc=class_members[base_name][1])
                elif kind in (2, 3, 23):  # Method, Function, Event
                    tier = "2"
                    if base_name in class_members:
                        _set_label_details(
                            item,
                            suffix=class_members[base_name][0],
                            desc=class_members[base_name][1],
                        )
                elif kind == 14:  # Keywords before global types
                    tier = "2.5"
                elif kind in _TYPE_KINDS and base_name in identifiers:
                    tier = "2.6"
                elif kind == 9:  # Module / Namespace
                    tier = "5"
                else:
                    tier = "3"

            # Case-insensitive sortText prevents ASCII uppercase ('Equals') beating lowercase ('cameraData')!
            # Tab sorts before digits, so Renderer precedes Renderer2DData.
            item["sortText"] = f"{tier}\t{label.lower()}\t{label}"
            out.append(item)
        return out

    def _annotate_from_clr(
        self,
        item: dict[str, Any],
        clr_type: ClrTypeInfo,
        member_name: str,
        kind: int | None,
    ) -> None:
        if clr_type.kind == "enum":
            if kind == 2 and member_name in ("CompareTo", "GetTypeCode", "HasFlag"):
                suffix, desc = {"CompareTo": ("(object target)", "int"),
                                "GetTypeCode": ("()", "TypeCode"),
                                "HasFlag": ("(Enum flag)", "bool")}[member_name]
                _set_label_details(item, suffix=suffix, desc=desc)
            f = clr_type.fields.get(member_name)
            if f is not None and f.constant is not None:
                _set_label_details(item, desc=f"= {f.constant}")
            return
        f = clr_type.fields.get(member_name)
        if f is not None and f.type_name:
            _set_label_details(item, desc=f.type_name)
            return
        getter = clr_type.methods.get(f"get_{member_name}")
        if getter and getter[0].return_type:
            _set_label_details(item, desc=getter[0].return_type)
            return
        ms = clr_type.methods.get(member_name)
        if ms:
            m0 = ms[0]
            if len(ms) == 1:
                suffix = f"({', '.join(m0.param_types)})"
            else:
                suffix = f"(+{len(ms) - 1} overloads)"
            _set_label_details(item, suffix=suffix, desc=m0.return_type)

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
                            "sortText": f"0_0_{score:02d}_{mname.lower()}",
                            "insertText": insert_text,
                            "insertTextFormat": 2,
                            "data": {"_wincUnitySynthetic": True},
                        }
                    )
        results.sort(key=lambda x: x["sortText"])
        return results[:20]

    def _ensure_buckets(self) -> None:
        sig = (len(self.type_index._exact), len(self.core_managed_index._exact))
        if sig == self._bucket_sig:
            return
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

    def _unimported_type_items(
        self,
        doc_text: str,
        imported_ns: list[str],
        prefix: str,
        existing_labels: set[str],
    ) -> tuple[list[dict[str, Any]], bool]:
        imported_set = set(imported_ns)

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

        self._ensure_buckets()

        matches: list[tuple[int, str, str, int]] = []
        for short, ns, kind in self._buckets.get(prefix[0].lower(), ()):
            if ns in imported_set or short in existing_labels:
                continue
            sc = _camel_match_score(prefix, short)
            if sc is not None:
                matches.append((sc, short, ns, kind))

        matches.sort(key=lambda t: (t[0], len(t[1]), t[1], t[2]))
        cap = 40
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
                    "sortText": f"4_{sc:02d}_{short.lower()}_{ns}",
                    "insertText": short,
                    "additionalTextEdits": [edit],
                    "data": {"_wincUnitySynthetic": True},
                }
            )
        return items, capped
