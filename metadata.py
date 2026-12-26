"""Pure-Python ECMA-335 PE/CLI metadata reader with on-demand single-type decoding."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
import re
import struct
import time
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
_FD_LITERAL = 0x0040

# Element types for Constant table (ECMA-335 II.23.1.16)
_CONST_FORMATS = {
    0x02: ("<?", 1),
    0x03: ("<H", 2),
    0x04: ("<b", 1),
    0x05: ("<B", 1),
    0x06: ("<h", 2),
    0x07: ("<H", 2),
    0x08: ("<i", 4),
    0x09: ("<I", 4),
    0x0A: ("<q", 8),
    0x0B: ("<Q", 8),
    0x0C: ("<f", 4),
    0x0D: ("<d", 8),
}

# Element type -> C# display name (ECMA-335 II.23.1.16)
_SIG_PRIMITIVES = {
    0x01: "void",
    0x02: "bool",
    0x03: "char",
    0x04: "sbyte",
    0x05: "byte",
    0x06: "short",
    0x07: "ushort",
    0x08: "int",
    0x09: "uint",
    0x0A: "long",
    0x0B: "ulong",
    0x0C: "float",
    0x0D: "double",
    0x0E: "string",
    0x16: "TypedReference",
    0x18: "nint",
    0x19: "nuint",
    0x1C: "object",
}

_RICH_CACHE_MAX = 128
_REFRESH_TTL_S = 2.0


@dataclass(frozen=True)
class ClrFieldInfo:
    name: str
    flags: int
    type_name: str = ""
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
    return_type: str = ""
    param_types: tuple[str, ...] = ()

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
    is_flags: bool = False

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

    def member_type(self, member: str) -> str:
        """Return concise C# type for a field, property, or method on this type."""
        f = self.fields.get(member)
        if f is not None and f.type_name:
            return f.type_name
        getter = self.methods.get(f"get_{member}")
        if getter and getter[0].return_type:
            return getter[0].return_type
        ms = self.methods.get(member)
        if ms and ms[0].return_type:
            return ms[0].return_type
        return ""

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


def _read_compressed_uint(buf: bytes, pos: int) -> tuple[int, int]:
    if pos >= len(buf):
        return 0, pos
    b0 = buf[pos]
    if (b0 & 0x80) == 0:
        return b0, pos + 1
    if (b0 & 0xC0) == 0x80 and pos + 2 <= len(buf):
        return ((b0 & 0x3F) << 8) | buf[pos + 1], pos + 2
    if pos + 4 <= len(buf):
        val = (
            ((b0 & 0x1F) << 24)
            | (buf[pos + 1] << 16)
            | (buf[pos + 2] << 8)
            | buf[pos + 3]
        )
        return val, pos + 4
    return 0, len(buf)


def _read_blob(data: bytes, blob_off: int, idx: int) -> bytes:
    if blob_off == 0 or idx == 0:
        return b""
    p = blob_off + idx
    if p >= len(data):
        return b""
    length, start = _read_compressed_uint(data, p)
    return data[start : start + length]


def _decode_sig_type(blob: bytes, pos: int, resolve_tdor) -> tuple[str, int]:
    """Decode one ECMA-335 Type signature element into a concise C# type name."""
    if pos >= len(blob):
        return "", pos
    elem = blob[pos]
    pos += 1
    while elem in (0x1F, 0x20, 0x45):  # CMOD_REQD, CMOD_OPT, PINNED
        if elem in (0x1F, 0x20):
            _, pos = _read_compressed_uint(blob, pos)
        if pos >= len(blob):
            return "", pos
        elem = blob[pos]
        pos += 1

    if elem in _SIG_PRIMITIVES:
        return _SIG_PRIMITIVES[elem], pos
    if elem in (0x11, 0x12):  # VALUETYPE / CLASS
        coded, pos = _read_compressed_uint(blob, pos)
        full = resolve_tdor(coded) or ""
        short = full.rsplit(".", 1)[-1].split("`", 1)[0]
        return short, pos
    if elem == 0x1D:  # SZARRAY
        inner, pos = _decode_sig_type(blob, pos, resolve_tdor)
        return (f"{inner}[]" if inner else "[]"), pos
    if elem == 0x10:  # BYREF
        inner, pos = _decode_sig_type(blob, pos, resolve_tdor)
        return (f"ref {inner}" if inner else "ref"), pos
    if elem == 0x0F:  # PTR
        inner, pos = _decode_sig_type(blob, pos, resolve_tdor)
        return (f"{inner}*" if inner else "void*"), pos
    if elem == 0x15:  # GENERICINST
        base, pos = _decode_sig_type(blob, pos, resolve_tdor)
        argc, pos = _read_compressed_uint(blob, pos)
        args: list[str] = []
        for _ in range(min(argc, 8)):
            a, pos = _decode_sig_type(blob, pos, resolve_tdor)
            args.append(a or "T")
        if base == "Nullable" and len(args) == 1:
            return f"{args[0]}?", pos
        return (f"{base}<{', '.join(args)}>" if base else ""), pos
    if elem in (0x13, 0x1E):  # VAR / MVAR (generic type parameter index)
        idx, pos = _read_compressed_uint(blob, pos)
        return (f"T{idx}" if idx else "T"), pos
    if elem == 0x14:  # Multi-dimensional ARRAY
        inner, pos = _decode_sig_type(blob, pos, resolve_tdor)
        rank, pos = _read_compressed_uint(blob, pos)
        nsizes, pos = _read_compressed_uint(blob, pos)
        for _ in range(nsizes):
            _, pos = _read_compressed_uint(blob, pos)
        nlo, pos = _read_compressed_uint(blob, pos)
        for _ in range(nlo):
            _, pos = _read_compressed_uint(blob, pos)
        commas = "," * max(0, rank - 1)
        return (f"{inner}[{commas}]" if inner else ""), pos
    return "", pos


def _decode_field_sig(blob: bytes, resolve_tdor) -> str:
    if len(blob) < 2 or blob[0] != 0x06:
        return ""
    t, _ = _decode_sig_type(blob, 1, resolve_tdor)
    return t


def _decode_method_sig(blob: bytes, resolve_tdor) -> tuple[str, tuple[str, ...]]:
    if len(blob) < 3:
        return "", ()
    cc = blob[0]
    pos = 1
    if cc & 0x10:  # GENERIC
        _, pos = _read_compressed_uint(blob, pos)
    param_count, pos = _read_compressed_uint(blob, pos)
    ret_type, pos = _decode_sig_type(blob, pos, resolve_tdor)
    params: list[str] = []
    for _ in range(min(param_count, 16)):
        pt, pos = _decode_sig_type(blob, pos, resolve_tdor)
        params.append(pt or "object")
    return ret_type, tuple(params)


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


def _prepare_tables(data: bytes):
    parsed = _open_metadata_streams(data)
    if parsed is None:
        return None
    str_off, blob_off, p, str_idx, guid_idx, blob_idx, counts = parsed
    if 2 not in counts:
        return None

    def tidx(tid: int) -> int:
        return 4 if counts.get(tid, 0) >= 65536 else 2

    def cidx(tids: tuple[int, ...], bits: int) -> int:
        mx = max(counts.get(t, 0) for t in tids)
        return 4 if mx >= (1 << (16 - bits)) else 2

    res_scope_sz = cidx((0x00, 0x1A, 0x23, 0x01), 2)
    tdef_or_ref_sz = cidx((0x02, 0x01, 0x1B), 2)
    member_ref_parent_sz = cidx((0x02, 0x01, 0x1A, 0x06, 0x1B), 3)
    has_const_sz = cidx((0x04, 0x08, 0x17), 2)

    row_sizes = {
        0x00: 2 + str_idx + guid_idx * 3,
        0x01: res_scope_sz + str_idx * 2,
        0x02: 4 + str_idx * 2 + tdef_or_ref_sz + tidx(4) + tidx(6),
        0x03: tidx(4),
        0x04: 2 + str_idx + blob_idx,
        0x05: tidx(6),
        0x06: 4 + 2 + 2 + str_idx + blob_idx + tidx(8),
        0x07: tidx(8),
        0x08: 2 + 2 + str_idx,
        0x09: tidx(2) + tdef_or_ref_sz,
        0x0A: member_ref_parent_sz + str_idx + blob_idx,
        0x0B: 2 + has_const_sz + blob_idx,
    }
    table_offsets: dict[int, int] = {}
    # ECMA-335 II.24.2.6: HasCustomAttribute and CustomAttributeType.
    attr_parent = cidx((6, 4, 1, 2, 8, 9, 10, 0, 14, 23, 20, 17, 26, 27,
                        32, 35, 38, 39, 40, 42, 44, 43), 5)
    row_sizes[0x0C] = attr_parent + cidx((6, 10), 3) + blob_idx
    for tid in range(0x0D):
        n = counts.get(tid, 0)
        if n:
            table_offsets[tid] = p
            p += n * row_sizes[tid]

    return (
        str_off,
        blob_off,
        str_idx,
        blob_idx,
        counts,
        row_sizes,
        table_offsets,
        res_scope_sz,
        tdef_or_ref_sz,
        has_const_sz,
        tidx(2),
        tidx(4),
        tidx(6),
    )


def read_single_type_metadata(dll_path: Path, target_full_type: str) -> ClrTypeInfo | None:
    """Decode rich metadata ONLY for `target_full_type` (P0-2: avoids instantiating whole DLL)."""
    try:
        data = dll_path.read_bytes()
    except OSError:
        return None
    prep = _prepare_tables(data)
    if prep is None:
        return None
    (
        str_off,
        blob_off,
        str_idx,
        blob_idx,
        counts,
        row_sizes,
        table_offsets,
        res_scope_sz,
        tdef_or_ref_sz,
        has_const_sz,
        td_sz,
        f_sz,
        m_sz,
    ) = prep

    def unpack_idx(size: int, off: int) -> int:
        return struct.unpack_from("<I" if size == 4 else "<H", data, off)[0]

    # Scan ONLY TypeDef name/ns to locate the 1 matching row (no object allocations!)
    n_td = counts[0x02]
    td_base = table_offsets[0x02]
    td_rsz = row_sizes[0x02]
    target_prefix = target_full_type + "`"
    match_idx = 0
    match_row: tuple[int, str, str, int, int, int] | None = None

    for idx in range(1, n_td + 1):
        off = td_base + (idx - 1) * td_rsz
        ni = unpack_idx(str_idx, off + 4)
        nsi = unpack_idx(str_idx, off + 4 + str_idx)
        nm = _read_cstr(data, str_off, ni)
        if not nm:
            continue
        ns = _read_cstr(data, str_off, nsi)
        full = f"{ns}.{nm}" if ns else nm
        if full == target_full_type or (match_idx == 0 and full.startswith(target_prefix)):
            flags = struct.unpack_from("<I", data, off)[0]
            ext = unpack_idx(tdef_or_ref_sz, off + 4 + str_idx * 2)
            flist = unpack_idx(f_sz, off + 4 + str_idx * 2 + tdef_or_ref_sz)
            mlist = unpack_idx(m_sz, off + 4 + str_idx * 2 + tdef_or_ref_sz + f_sz)
            match_idx = idx
            match_row = (flags, ns, nm, ext, flist, mlist)
            if full == target_full_type:
                break

    if match_row is None:
        return None

    flags, ns, nm, ext, flist, mlist = match_row
    if match_idx < n_td:
        next_off = td_base + match_idx * td_rsz
        f_end = unpack_idx(f_sz, next_off + 4 + str_idx * 2 + tdef_or_ref_sz)
        m_end = unpack_idx(m_sz, next_off + 4 + str_idx * 2 + tdef_or_ref_sz + f_sz)
    else:
        f_end = counts.get(0x04, 0) + 1
        m_end = counts.get(0x06, 0) + 1

    # Lazy TypeDefOrRef resolver (direct random access into TypeDef/TypeRef — O(1)!)
    tr_base = table_offsets.get(0x01, 0)
    tr_rsz = row_sizes[0x01]
    n_tr = counts.get(0x01, 0)

    def resolve_tdor(coded: int) -> str | None:
        if coded == 0:
            return None
        tag = coded & 0x3
        row = coded >> 2
        if tag == 0 and 1 <= row <= n_td:
            o = td_base + (row - 1) * td_rsz
            rn = _read_cstr(data, str_off, unpack_idx(str_idx, o + 4))
            rns = _read_cstr(data, str_off, unpack_idx(str_idx, o + 4 + str_idx))
            return f"{rns}.{rn}" if rns else rn
        if tag == 1 and 1 <= row <= n_tr and tr_base:
            o = tr_base + (row - 1) * tr_rsz
            rn = _read_cstr(data, str_off, unpack_idx(str_idx, o + res_scope_sz))
            rns = _read_cstr(data, str_off, unpack_idx(str_idx, o + res_scope_sz + str_idx))
            return f"{rns}.{rn}" if rns else rn
        return None

    # Constants ONLY for field rows in [flist, f_end)
    field_constants: dict[int, int | float | bool | str] = {}
    if 0x0B in table_offsets and f_end > flist:
        off = table_offsets[0x0B]
        rsz = row_sizes[0x0B]
        for _ in range(counts[0x0B]):
            parent = unpack_idx(has_const_sz, off + 2)
            if (parent & 0x3) == 0:
                frow = parent >> 2
                if flist <= frow < f_end:
                    etype = data[off]
                    bidx = unpack_idx(blob_idx, off + 2 + has_const_sz)
                    blob = _read_blob(data, blob_off, bidx)
                    if etype in _CONST_FORMATS:
                        fmt, sz = _CONST_FORMATS[etype]
                        if len(blob) >= sz:
                            field_constants[frow] = struct.unpack_from(fmt, blob, 0)[0]
                    elif etype == 0x0E:
                        field_constants[frow] = blob.decode("utf-16-le", "ignore")
            off += rsz

    # Fields ONLY in [flist, f_end)
    fields: dict[str, ClrFieldInfo] = {}
    if 0x04 in table_offsets and f_end > flist:
        f_base = table_offsets[0x04]
        f_rsz = row_sizes[0x04]
        n_f = counts[0x04]
        for frow in range(flist, min(f_end, n_f + 1)):
            o = f_base + (frow - 1) * f_rsz
            fflags = struct.unpack_from("<H", data, o)[0]
            fname = _read_cstr(data, str_off, unpack_idx(str_idx, o + 2))
            if not fname or fname == "value__":
                continue
            fsig = _read_blob(data, blob_off, unpack_idx(blob_idx, o + 2 + str_idx))
            ftype = _decode_field_sig(fsig, resolve_tdor)
            fields[fname] = ClrFieldInfo(
                name=fname,
                flags=fflags,
                type_name=ftype,
                constant=field_constants.get(frow),
            )

    # Methods ONLY in [mlist, m_end)
    methods_tmp: dict[str, list[ClrMethodInfo]] = {}
    if 0x06 in table_offsets and m_end > mlist:
        m_base = table_offsets[0x06]
        m_rsz = row_sizes[0x06]
        n_m = counts[0x06]
        for mrow in range(mlist, min(m_end, n_m + 1)):
            o = m_base + (mrow - 1) * m_rsz
            mflags = struct.unpack_from("<H", data, o + 6)[0]
            mname = _read_cstr(data, str_off, unpack_idx(str_idx, o + 8))
            if not mname or mname.startswith("<"):
                continue
            msig = _read_blob(data, blob_off, unpack_idx(blob_idx, o + 8 + str_idx))
            ret_t, param_ts = _decode_method_sig(msig, resolve_tdor)
            methods_tmp.setdefault(mname, []).append(
                ClrMethodInfo(
                    name=mname,
                    flags=mflags,
                    return_type=ret_t,
                    param_types=param_ts,
                )
            )

    # Interfaces ONLY for match_idx
    interfaces: list[str] = []
    if 0x09 in table_offsets:
        off = table_offsets[0x09]
        rsz = row_sizes[0x09]
        for _ in range(counts[0x09]):
            cls_row = unpack_idx(td_sz, off)
            if cls_row == match_idx:
                iface_name = resolve_tdor(unpack_idx(tdef_or_ref_sz, off + td_sz))
                if iface_name:
                    interfaces.append(iface_name)
            off += rsz

    # Only inspect attributes for enums. Never infer [Flags] from powers of two.
    base_type = resolve_tdor(ext)
    is_flags = False
    if base_type == "System.Enum" and 12 in table_offsets and 10 in table_offsets:
        ctor_size = 4 if max(counts.get(6, 0), counts[10]) >= 8192 else 2
        parent_size = row_sizes[12] - blob_idx - ctor_size
        owner_size = row_sizes[10] - str_idx - blob_idx
        for i in range(counts[12]):
            off = table_offsets[12] + i * row_sizes[12]
            if unpack_idx(parent_size, off) != (match_idx << 5 | 3):
                continue
            ctor = unpack_idx(ctor_size, off + parent_size)
            if ctor & 7 != 3 or not 1 <= ctor >> 3 <= counts[10]:
                continue
            ref = table_offsets[10] + ((ctor >> 3) - 1) * row_sizes[10]
            owner = unpack_idx(owner_size, ref)
            if owner & 7 == 1 and resolve_tdor((owner >> 3) << 2 | 1) == "System.FlagsAttribute":
                is_flags = True
                break

    return ClrTypeInfo(
        is_flags=is_flags,
        namespace=ns,
        name=nm,
        flags=flags,
        base_type=base_type,
        interfaces=tuple(interfaces),
        fields=fields,
        methods={k: tuple(v) for k, v in methods_tmp.items()},
    )


def read_assembly_metadata(dll_path: Path) -> dict[str, ClrTypeInfo]:
    """Compatibility helper returning ClrTypeInfo map (prefer `read_single_type_metadata`)."""
    types = read_typedefs(dll_path)
    out: dict[str, ClrTypeInfo] = {}
    for full in types:
        ti = read_single_type_metadata(dll_path, full)
        if ti is not None:
            out[ti.full_name] = ti
    return out


def extract_decompiled_type(uri: str) -> str | None:
    """Extract fully-qualified type name from a csharp-ls decompiled metadata URI."""
    if not uri.startswith("csharp:"):
        return None
    match = _DECOMPILED_RE.search(unquote(uri))
    return match.group(1) if match else None


class TypeIndex:
    """TTL-throttled, LRU-bounded map from C# type names to assembly/project names."""

    def __init__(self) -> None:
        self._exact: dict[str, set[str]] = {}
        self._base: dict[str, set[str]] = {}
        self._short: dict[str, set[str]] = {}
        self._indexed_keys: tuple[tuple[str, Path, int, int], ...] = ()
        self._last_check_ts: float = 0.0
        self._last_input_keys: tuple[tuple[str, Path], ...] = ()
        # Bounded LRU for single-type ClrTypeInfo entries (P0-2: ~0.05 MiB vs ~60 MiB!)
        self._rich_lru: OrderedDict[tuple[Path, int, str], ClrTypeInfo | None] = OrderedDict()

    def invalidate(self) -> None:
        self._last_check_ts = 0.0

    def _refresh(self, project_dlls: dict[str, Path], force: bool = False) -> None:
        now = time.monotonic()
        input_keys = tuple(sorted(project_dlls.items()))
        # P0-3: Skip repeating 67+ stat() syscalls within TTL when the DLL set hasn't changed.
        if (
            not force
            and self._indexed_keys
            and input_keys == self._last_input_keys
            and (now - self._last_check_ts) < _REFRESH_TTL_S
        ):
            return

        signature: list[tuple[str, Path, int, int]] = []
        for proj, dll in input_keys:
            try:
                st = dll.stat()
            except OSError:
                continue
            signature.append((proj, dll, st.st_mtime_ns, st.st_size))
        self._last_check_ts = now
        self._last_input_keys = input_keys
        sig_tuple = tuple(signature)
        if sig_tuple == self._indexed_keys:
            return

        exact: dict[str, set[str]] = {}
        base: dict[str, set[str]] = {}
        short: dict[str, set[str]] = {}
        for proj, dll, _mtime_ns, _size in sig_tuple:
            for full_name in read_typedefs(dll):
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
        """Lazily decode ONLY `full_type` from `dll_path` with bounded LRU caching."""
        try:
            mtime = dll_path.stat().st_mtime_ns
        except OSError:
            return None
        key = (dll_path, mtime, full_type)
        if key in self._rich_lru:
            self._rich_lru.move_to_end(key)
            return self._rich_lru[key]
        info = read_single_type_metadata(dll_path, full_type)
        self._rich_lru[key] = info
        if len(self._rich_lru) > _RICH_CACHE_MAX:
            self._rich_lru.popitem(last=False)
        return info
