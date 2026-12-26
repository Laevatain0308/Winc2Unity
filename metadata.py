"""Pure-Python ECMA-335 PE/CLI metadata reader for Unity DLLs."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import struct
from urllib.parse import unquote

_DECOMPILED_RE = re.compile(r"/decompiled/(.+?)\.cs$", re.IGNORECASE)

# TypeAttributes (ECMA-335 II.23.1.15)
_TD_VIS_MASK = 0x00000007
_TD_INTERFACE = 0x00000020
_TD_ABSTRACT = 0x00000080
_TD_SEALED = 0x00000100

# MethodAttributes (ECMA-335 II.23.1.10)
_MD_ACCESS_MASK = 0x0007
_MD_STATIC = 0x0010
_MD_FINAL = 0x0020
_MD_VIRTUAL = 0x0040
_MD_NEWSLOT = 0x0100
_MD_ABSTRACT = 0x0400

# FieldAttributes (ECMA-335 II.23.1.5)
_FD_ACCESS_MASK = 0x0007
_FD_STATIC = 0x0010
_FD_INITONLY = 0x0020
_FD_LITERAL = 0x0040

# Element types for Constant table (ECMA-335 II.23.1.16)
_CONST_FORMATS = {
    0x02: ("<?", 1),   # BOOLEAN
    0x03: ("<H", 2),   # CHAR
    0x04: ("<b", 1),   # I1
    0x05: ("<B", 1),   # U1
    0x06: ("<h", 2),   # I2
    0x07: ("<H", 2),   # U2
    0x08: ("<i", 4),   # I4
    0x09: ("<I", 4),   # U4
    0x0A: ("<q", 8),   # I8
    0x0B: ("<Q", 8),   # U8
    0x0C: ("<f", 4),   # R4
    0x0D: ("<d", 8),   # R8
}


@dataclass(frozen=True)
class ClrFieldInfo:
    name: str
    flags: int
    constant: int | float | bool | str | None = None

    @property
    def visibility(self) -> str:
        acc = self.flags & _FD_ACCESS_MASK
        return {
            6: "public",
            4: "protected",
            3: "internal",
            5: "protected internal",
            2: "private protected",
            1: "private",
        }.get(acc, "")

    @property
    def is_literal(self) -> bool:
        return bool(self.flags & _FD_LITERAL)

    @property
    def is_static(self) -> bool:
        return bool(self.flags & _FD_STATIC)


@dataclass(frozen=True)
class ClrMethodInfo:
    name: str
    flags: int

    @property
    def modifiers(self) -> str:
        parts: list[str] = []
        acc = self.flags & _MD_ACCESS_MASK
        vis = {
            6: "public",
            4: "protected",
            3: "internal",
            5: "protected internal",
            2: "private protected",
            1: "private",
        }.get(acc, "")
        if vis:
            parts.append(vis)
        if self.flags & _MD_STATIC:
            parts.append("static")
        elif self.flags & _MD_ABSTRACT:
            parts.append("abstract")
        elif self.flags & _MD_VIRTUAL:
            if not (self.flags & _MD_FINAL):
                if self.flags & _MD_NEWSLOT:
                    parts.append("virtual")
                else:
                    parts.append("override")
        return " ".join(parts)


@dataclass(frozen=True)
class ClrTypeInfo:
    namespace: str
    name: str
    flags: int
    base_type: str | None
    interfaces: tuple[str, ...]
    fields: dict[str, ClrFieldInfo]
    methods: dict[str, tuple[ClrMethodInfo, ...]]

    @property
    def full_name(self) -> str:
        return f"{self.namespace}.{self.name}" if self.namespace else self.name

    @property
    def kind(self) -> str:
        if self.flags & _TD_INTERFACE:
            return "interface"
        if self.base_type == "System.Enum":
            return "enum"
        if self.base_type == "System.ValueType" and self.full_name != "System.Enum":
            return "struct"
        if self.base_type in ("System.MulticastDelegate", "System.Delegate"):
            return "delegate"
        return "class"

    @property
    def visibility(self) -> str:
        vis = self.flags & _TD_VIS_MASK
        return {
            1: "public",
            2: "public",
            3: "private",
            4: "protected",
            5: "internal",
            6: "protected internal",
            7: "private protected",
            0: "internal",
        }.get(vis, "public")

    def format_declaration(self) -> str:
        parts = [self.visibility]
        k = self.kind
        if k == "class":
            if (self.flags & _TD_ABSTRACT) and (self.flags & _TD_SEALED):
                parts.append("static")
            elif self.flags & _TD_ABSTRACT:
                parts.append("abstract")
            elif self.flags & _TD_SEALED:
                parts.append("sealed")
        parts.append(k)
        clean_name = self.name.split("`", 1)[0]
        parts.append(clean_name)
        header = " ".join(parts)

        bases: list[str] = []
        if k == "class" and self.base_type and self.base_type not in (
            "System.Object",
            "System.ValueType",
            "System.Enum",
        ):
            bases.append(self.base_type.rsplit(".", 1)[-1].split("`", 1)[0])
        for iface in self.interfaces:
            short = iface.rsplit(".", 1)[-1].split("`", 1)[0]
            if short and short not in bases:
                bases.append(short)
        if bases:
            header += " : " + ", ".join(bases)
        return header


def _open_metadata_streams(data: bytes):
    """Locate ECMA-335 #Strings, #Blob, and table stream (#~ / #-) in a PE binary."""
    if len(data) < 0x40 or data[:2] != b"MZ":
        return None
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return None
    num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    if opt_off + opt_size > len(data):
        return None
    magic = struct.unpack_from("<H", data, opt_off)[0]
    dd_off = opt_off + (96 if magic == 0x10B else 112)
    if dd_off + 15 * 8 > len(data):
        return None
    cli_rva, _ = struct.unpack_from("<II", data, dd_off + 14 * 8)
    if cli_rva == 0:
        return None

    sec_off = opt_off + opt_size
    sections: list[tuple[int, int, int]] = []
    for i in range(num_sec):
        entry = sec_off + i * 40
        if entry + 40 > len(data):
            break
        vsize, va, rsize, roff = struct.unpack_from("<IIII", data, entry + 8)
        sections.append((va, max(vsize, rsize), roff))

    def rva_to_off(rva: int) -> int | None:
        for va, size, roff in sections:
            if va <= rva < va + size:
                return roff + (rva - va)
        return None

    cli_off = rva_to_off(cli_rva)
    if cli_off is None or cli_off + 16 > len(data):
        return None
    md_rva, _ = struct.unpack_from("<II", data, cli_off + 8)
    md_off = rva_to_off(md_rva)
    if md_off is None or md_off + 20 > len(data) or data[md_off : md_off + 4] != b"BSJB":
        return None
    ver_len = struct.unpack_from("<I", data, md_off + 12)[0]
    pos = md_off + 16 + ver_len + 2
    if pos + 2 > len(data):
        return None
    num_streams = struct.unpack_from("<H", data, pos)[0]
    pos += 2
    streams: dict[str, tuple[int, int]] = {}
    for _ in range(num_streams):
        if pos + 8 > len(data):
            return None
        soff, ssz = struct.unpack_from("<II", data, pos)
        pos += 8
        end = data.find(b"\x00", pos)
        if end < 0:
            return None
        name = data[pos:end].decode("ascii", "ignore")
        pos = (end + 4) & ~3
        streams[name] = (md_off + soff, ssz)

    if "#Strings" not in streams:
        return None
    tbl_stream = streams.get("#~") or streams.get("#-")
    if tbl_stream is None:
        return None
    str_off, _ = streams["#Strings"]
    blob_off, _ = streams.get("#Blob", (0, 0))
    tbl_off, _ = tbl_stream
    if tbl_off + 24 > len(data):
        return None
    heap_sizes = data[tbl_off + 6]
    str_idx = 4 if (heap_sizes & 1) else 2
    guid_idx = 4 if (heap_sizes & 2) else 2
    blob_idx = 4 if (heap_sizes & 4) else 2
    valid = struct.unpack_from("<Q", data, tbl_off + 8)[0]
    p = tbl_off + 24
    counts: dict[int, int] = {}
    for tid in range(64):
        if valid & (1 << tid):
            if p + 4 > len(data):
                return None
            counts[tid] = struct.unpack_from("<I", data, p)[0]
            p += 4
    return str_off, blob_off, p, str_idx, guid_idx, blob_idx, counts


def _read_cstr(data: bytes, str_off: int, idx: int) -> str:
    if idx == 0:
        return ""
    start = str_off + idx
    end = data.find(b"\x00", start)
    if end <= start:
        return ""
    return data[start:end].decode("utf-8", "ignore")


def _read_blob(data: bytes, blob_off: int, idx: int) -> bytes:
    if blob_off == 0 or idx == 0:
        return b""
    p = blob_off + idx
    if p >= len(data):
        return b""
    b0 = data[p]
    if (b0 & 0x80) == 0:
        length, start = b0, p + 1
    elif (b0 & 0xC0) == 0x80:
        if p + 2 > len(data):
            return b""
        length, start = ((b0 & 0x3F) << 8) | data[p + 1], p + 2
    else:
        if p + 4 > len(data):
            return b""
        length = (
            ((b0 & 0x1F) << 24)
            | (data[p + 1] << 16)
            | (data[p + 2] << 8)
            | data[p + 3]
        )
        start = p + 4
    return data[start : start + length]


def read_typedefs(dll_path: Path) -> list[str]:
    """Return full type names (Namespace.Name) defined in a .NET PE/CLI assembly."""
    try:
        data = dll_path.read_bytes()
    except OSError:
        return []
    parsed = _open_metadata_streams(data)
    if parsed is None:
        return []
    str_off, _blob_off, p, str_idx, guid_idx, _blob_idx, counts = parsed
    if 2 not in counts:
        return []

    def tidx(tid: int) -> int:
        return 4 if counts.get(tid, 0) >= 65536 else 2

    def cidx(tids: tuple[int, ...], bits: int) -> int:
        mx = max(counts.get(t, 0) for t in tids)
        return 4 if mx >= (1 << (16 - bits)) else 2

    if 0 in counts:
        p += counts[0] * (2 + str_idx + guid_idx * 3)
    if 1 in counts:
        res_sz = cidx((0, 0x1A, 0x23, 0x01), 2)
        p += counts[1] * (res_sz + str_idx * 2)

    extends_sz = cidx((2, 1, 0x1B), 2)
    row_sz = 4 + str_idx * 2 + extends_sz + tidx(4) + tidx(6)
    idx_fmt = "<I" if str_idx == 4 else "<H"
    out: list[str] = []
    limit = len(data)
    for _ in range(counts[2]):
        if p + row_sz > limit:
            break
        name_i = struct.unpack_from(idx_fmt, data, p + 4)[0]
        ns_i = struct.unpack_from(idx_fmt, data, p + 4 + str_idx)[0]
        p += row_sz
        name = _read_cstr(data, str_off, name_i)
        if not name or name == "<Module>" or name.startswith("<"):
            continue
        ns = _read_cstr(data, str_off, ns_i)
        out.append(f"{ns}.{name}" if ns else name)
    return out


def read_assembly_metadata(dll_path: Path) -> dict[str, ClrTypeInfo]:
    """Parse TypeDef, TypeRef, Field, MethodDef, InterfaceImpl, and Constant tables."""
    try:
        data = dll_path.read_bytes()
    except OSError:
        return {}
    parsed = _open_metadata_streams(data)
    if parsed is None:
        return {}
    str_off, blob_off, p, str_idx, guid_idx, blob_idx, counts = parsed
    if 2 not in counts:
        return {}

    def tidx(tid: int) -> int:
        return 4 if counts.get(tid, 0) >= 65536 else 2

    def cidx(tids: tuple[int, ...], bits: int) -> int:
        mx = max(counts.get(t, 0) for t in tids)
        return 4 if mx >= (1 << (16 - bits)) else 2

    def unpack_idx(size: int, off: int) -> int:
        return struct.unpack_from("<I" if size == 4 else "<H", data, off)[0]

    # Table row sizes for tables 0..11 (ECMA-335 II.22)
    res_scope_sz = cidx((0x00, 0x1A, 0x23, 0x01), 2)
    tdef_or_ref_sz = cidx((0x02, 0x01, 0x1B), 2)
    member_ref_parent_sz = cidx((0x02, 0x01, 0x1A, 0x06, 0x1B), 3)
    has_const_sz = cidx((0x04, 0x08, 0x17), 2)

    row_sizes = {
        0x00: 2 + str_idx + guid_idx * 3,                              # Module
        0x01: res_scope_sz + str_idx * 2,                              # TypeRef
        0x02: 4 + str_idx * 2 + tdef_or_ref_sz + tidx(4) + tidx(6),    # TypeDef
        0x03: tidx(4),                                                 # FieldPtr
        0x04: 2 + str_idx + blob_idx,                                  # Field
        0x05: tidx(6),                                                 # MethodPtr
        0x06: 4 + 2 + 2 + str_idx + blob_idx + tidx(8),                # MethodDef
        0x07: tidx(8),                                                 # ParamPtr
        0x08: 2 + 2 + str_idx,                                         # Param
        0x09: tidx(2) + tdef_or_ref_sz,                                # InterfaceImpl
        0x0A: member_ref_parent_sz + str_idx + blob_idx,               # MemberRef
        0x0B: 2 + has_const_sz + blob_idx,                             # Constant
    }

    table_offsets: dict[int, int] = {}
    for tid in range(0x0C):
        n = counts.get(tid, 0)
        if n:
            table_offsets[tid] = p
            p += n * row_sizes[tid]

    # 1. TypeRef (1-indexed)
    type_refs: list[str] = [""]
    if 0x01 in table_offsets:
        off = table_offsets[0x01]
        rsz = row_sizes[0x01]
        for _ in range(counts[0x01]):
            ni = unpack_idx(str_idx, off + res_scope_sz)
            nsi = unpack_idx(str_idx, off + res_scope_sz + str_idx)
            nm = _read_cstr(data, str_off, ni)
            ns = _read_cstr(data, str_off, nsi)
            type_refs.append(f"{ns}.{nm}" if ns else nm)
            off += rsz

    # 2. TypeDef raw rows (1-indexed)
    td_rows: list[tuple[int, str, str, int, int, int]] = [(0, "", "", 0, 1, 1)]
    td_names: list[str] = [""]
    off = table_offsets[0x02]
    rsz = row_sizes[0x02]
    f_sz = tidx(4)
    m_sz = tidx(6)
    for _ in range(counts[0x02]):
        flags = struct.unpack_from("<I", data, off)[0]
        ni = unpack_idx(str_idx, off + 4)
        nsi = unpack_idx(str_idx, off + 4 + str_idx)
        ext = unpack_idx(tdef_or_ref_sz, off + 4 + str_idx * 2)
        flist = unpack_idx(f_sz, off + 4 + str_idx * 2 + tdef_or_ref_sz)
        mlist = unpack_idx(m_sz, off + 4 + str_idx * 2 + tdef_or_ref_sz + f_sz)
        nm = _read_cstr(data, str_off, ni)
        ns = _read_cstr(data, str_off, nsi)
        td_rows.append((flags, ns, nm, ext, flist, mlist))
        td_names.append(f"{ns}.{nm}" if ns else nm)
        off += rsz

    def decode_type_def_or_ref(coded: int) -> str | None:
        if coded == 0:
            return None
        tag = coded & 0x3
        idx = coded >> 2
        if tag == 0 and 0 < idx < len(td_names):
            return td_names[idx]
        if tag == 1 and 0 < idx < len(type_refs):
            return type_refs[idx]
        return None

    # 3. Constant values for Field rows (HasConstant tag 0 = Field)
    field_constants: dict[int, int | float | bool | str] = {}
    if 0x0B in table_offsets:
        off = table_offsets[0x0B]
        rsz = row_sizes[0x0B]
        for _ in range(counts[0x0B]):
            etype = data[off]
            parent = unpack_idx(has_const_sz, off + 2)
            bidx = unpack_idx(blob_idx, off + 2 + has_const_sz)
            off += rsz
            if (parent & 0x3) != 0:
                continue
            field_row = parent >> 2
            blob = _read_blob(data, blob_off, bidx)
            if etype in _CONST_FORMATS:
                fmt, sz = _CONST_FORMATS[etype]
                if len(blob) >= sz:
                    field_constants[field_row] = struct.unpack_from(fmt, blob, 0)[0]
            elif etype == 0x0E:  # STRING (UTF-16LE)
                field_constants[field_row] = blob.decode("utf-16-le", "ignore")

    # 4. Fields (1-indexed)
    field_rows: list[tuple[int, str]] = [(0, "")]
    if 0x04 in table_offsets:
        off = table_offsets[0x04]
        rsz = row_sizes[0x04]
        for _ in range(counts[0x04]):
            fflags = struct.unpack_from("<H", data, off)[0]
            ni = unpack_idx(str_idx, off + 2)
            field_rows.append((fflags, _read_cstr(data, str_off, ni)))
            off += rsz

    # 5. Methods (1-indexed)
    method_rows: list[tuple[int, str]] = [(0, "")]
    if 0x06 in table_offsets:
        off = table_offsets[0x06]
        rsz = row_sizes[0x06]
        for _ in range(counts[0x06]):
            mflags = struct.unpack_from("<H", data, off + 6)[0]
            ni = unpack_idx(str_idx, off + 8)
            method_rows.append((mflags, _read_cstr(data, str_off, ni)))
            off += rsz

    # 6. InterfaceImpl (TypeDef row -> list of interface names)
    td_interfaces: dict[int, list[str]] = {}
    if 0x09 in table_offsets:
        off = table_offsets[0x09]
        rsz = row_sizes[0x09]
        td_sz = tidx(2)
        for _ in range(counts[0x09]):
            cls_row = unpack_idx(td_sz, off)
            iface_coded = unpack_idx(tdef_or_ref_sz, off + td_sz)
            iface_name = decode_type_def_or_ref(iface_coded)
            if iface_name:
                td_interfaces.setdefault(cls_row, []).append(iface_name)
            off += rsz

    # Assemble ClrTypeInfo map
    n_td = counts[0x02]
    n_fields = counts.get(0x04, 0)
    n_methods = counts.get(0x06, 0)
    result: dict[str, ClrTypeInfo] = {}
    for idx in range(1, n_td + 1):
        flags, ns, nm, ext, flist, mlist = td_rows[idx]
        if not nm or nm == "<Module>" or nm.startswith("<"):
            continue
        f_end = td_rows[idx + 1][4] if idx < n_td else n_fields + 1
        m_end = td_rows[idx + 1][5] if idx < n_td else n_methods + 1

        fields: dict[str, ClrFieldInfo] = {}
        for frow in range(flist, min(f_end, len(field_rows))):
            fflags, fname = field_rows[frow]
            if fname and fname != "value__":
                fields[fname] = ClrFieldInfo(
                    name=fname, flags=fflags, constant=field_constants.get(frow)
                )

        methods_tmp: dict[str, list[ClrMethodInfo]] = {}
        for mrow in range(mlist, min(m_end, len(method_rows))):
            mflags, mname = method_rows[mrow]
            if mname and not mname.startswith("<"):
                methods_tmp.setdefault(mname, []).append(
                    ClrMethodInfo(name=mname, flags=mflags)
                )

        info = ClrTypeInfo(
            namespace=ns,
            name=nm,
            flags=flags,
            base_type=decode_type_def_or_ref(ext),
            interfaces=tuple(td_interfaces.get(idx, ())),
            fields=fields,
            methods={k: tuple(v) for k, v in methods_tmp.items()},
        )
        result[info.full_name] = info
    return result


def extract_decompiled_type(uri: str) -> str | None:
    """Extract fully-qualified type name from a csharp-ls decompiled metadata URI."""
    if not uri.startswith("csharp:"):
        return None
    match = _DECOMPILED_RE.search(unquote(uri))
    return match.group(1) if match else None


class TypeIndex:
    """Lazy, mtime-cached map from C# type names to assembly/project names."""

    def __init__(self) -> None:
        self._dll_cache: dict[Path, tuple[int, int, list[str]]] = {}
        self._rich_cache: dict[Path, tuple[int, int, dict[str, ClrTypeInfo]]] = {}
        self._exact: dict[str, set[str]] = {}
        self._base: dict[str, set[str]] = {}
        self._short: dict[str, set[str]] = {}
        self._indexed_keys: tuple[tuple[str, Path, int, int], ...] = ()

    def _refresh(self, project_dlls: dict[str, Path]) -> None:
        signature: list[tuple[str, Path, int, int]] = []
        for proj, dll in sorted(project_dlls.items()):
            try:
                st = dll.stat()
            except OSError:
                continue
            signature.append((proj, dll, st.st_mtime_ns, st.st_size))
        sig_tuple = tuple(signature)
        if sig_tuple == self._indexed_keys:
            return

        exact: dict[str, set[str]] = {}
        base: dict[str, set[str]] = {}
        short: dict[str, set[str]] = {}
        for proj, dll, mtime_ns, size in sig_tuple:
            cached = self._dll_cache.get(dll)
            if cached and cached[0] == mtime_ns and cached[1] == size:
                types = cached[2]
            else:
                types = read_typedefs(dll)
                self._dll_cache[dll] = (mtime_ns, size, types)
            for full_name in types:
                exact.setdefault(full_name, set()).add(proj)
                stripped = full_name.split("`", 1)[0]
                if stripped != full_name:
                    base.setdefault(stripped, set()).add(proj)
                short_name = stripped.rsplit(".", 1)[-1]
                short.setdefault(short_name, set()).add(full_name)
        self._exact = exact
        self._base = base
        self._short = short
        self._indexed_keys = sig_tuple

    def lookup(self, full_type: str, project_dlls: dict[str, Path]) -> set[str]:
        """Find candidate project names defining `full_type` (handles generics & nested types)."""
        self._refresh(project_dlls)
        candidates = [full_type]
        clean = re.sub(r"<[^>]*>", "", full_type).replace("+", ".")
        if clean != full_type:
            candidates.append(clean)
        parts = clean.split(".")
        for end in range(len(parts) - 1, 0, -1):
            candidates.append(".".join(parts[:end]))
        for cand in candidates:
            if cand in self._exact:
                return set(self._exact[cand])
            if cand in self._base:
                return set(self._base[cand])
        return set()

    def resolve_short_name(
        self,
        short_or_qualified: str,
        namespaces: list[str],
        project_dlls: dict[str, Path],
    ) -> list[tuple[str, str, Path]]:
        """Resolve a C# type name using file `using` namespaces -> [(full_type, asm_key, dll)]."""
        self._refresh(project_dlls)
        clean = re.sub(r"<[^>]*>", "", short_or_qualified).strip()
        if not clean:
            return []

        tried: list[str] = []
        if "." in clean:
            tried.append(clean)
        for ns in namespaces:
            if ns:
                tried.append(f"{ns}.{clean}")
        tried.append(clean)

        hits: list[tuple[str, str, Path]] = []
        seen: set[tuple[str, str]] = set()
        for cand in tried:
            owners = self._exact.get(cand) or self._base.get(cand)
            if owners:
                for asm in sorted(owners):
                    dll = project_dlls.get(asm)
                    if dll and (cand, asm) not in seen:
                        seen.add((cand, asm))
                        hits.append((cand, asm, dll))
        if hits:
            return hits

        # Fallback: unambiguous match by short type name
        short_key = clean.rsplit(".", 1)[-1]
        full_cands = self._short.get(short_key)
        if full_cands and len(full_cands) == 1:
            only = next(iter(full_cands))
            for asm in sorted(self._exact.get(only, ())):
                dll = project_dlls.get(asm)
                if dll:
                    hits.append((only, asm, dll))
        return hits

    def get_type_info(self, dll_path: Path, full_type: str) -> ClrTypeInfo | None:
        """Lazily parse rich ECMA-335 metadata for a single DLL and return `ClrTypeInfo`."""
        try:
            st = dll_path.stat()
        except OSError:
            return None
        cached = self._rich_cache.get(dll_path)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            table = cached[2]
        else:
            table = read_assembly_metadata(dll_path)
            self._rich_cache[dll_path] = (st.st_mtime_ns, st.st_size, table)
        if full_type in table:
            return table[full_type]
        # Generic arity fallback: e.g. NativeArray -> NativeArray`1
        prefix = full_type + "`"
        for k, v in table.items():
            if k.startswith(prefix):
                return v
        return None
