"""Pure-Python ECMA-335 TypeDef reader for mapping compiled Unity DLLs to types."""
from __future__ import annotations

from pathlib import Path
import re
import struct
from urllib.parse import unquote

_DECOMPILED_RE = re.compile(r"/decompiled/(.+?)\.cs$", re.IGNORECASE)


def read_typedefs(dll_path: Path) -> list[str]:
    """Return full type names (Namespace.Name) defined in a .NET PE/CLI assembly."""
    try:
        data = dll_path.read_bytes()
    except OSError:
        return []
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off:pe_off + 4] != b"PE\x00\x00":
        return []
    num_sec = struct.unpack_from("<H", data, pe_off + 6)[0]
    opt_size = struct.unpack_from("<H", data, pe_off + 20)[0]
    opt_off = pe_off + 24
    if opt_off + opt_size > len(data):
        return []
    magic = struct.unpack_from("<H", data, opt_off)[0]
    dd_off = opt_off + (96 if magic == 0x10B else 112)
    if dd_off + 15 * 8 > len(data):
        return []
    cli_rva, _ = struct.unpack_from("<II", data, dd_off + 14 * 8)
    if cli_rva == 0:
        return []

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
        return []
    md_rva, _ = struct.unpack_from("<II", data, cli_off + 8)
    md_off = rva_to_off(md_rva)
    if md_off is None or md_off + 20 > len(data) or data[md_off:md_off + 4] != b"BSJB":
        return []
    ver_len = struct.unpack_from("<I", data, md_off + 12)[0]
    pos = md_off + 16 + ver_len + 2
    if pos + 2 > len(data):
        return []
    num_streams = struct.unpack_from("<H", data, pos)[0]
    pos += 2
    streams: dict[str, tuple[int, int]] = {}
    for _ in range(num_streams):
        if pos + 8 > len(data):
            return []
        soff, ssz = struct.unpack_from("<II", data, pos)
        pos += 8
        end = data.find(b"\x00", pos)
        if end < 0:
            return []
        name = data[pos:end].decode("ascii", "ignore")
        pos = (end + 4) & ~3
        streams[name] = (md_off + soff, ssz)

    if "#Strings" not in streams:
        return []
    tbl_stream = streams.get("#~") or streams.get("#-")
    if tbl_stream is None:
        return []
    str_off, _ = streams["#Strings"]
    tbl_off, _ = tbl_stream
    if tbl_off + 24 > len(data):
        return []
    heap_sizes = data[tbl_off + 6]
    str_idx = 4 if (heap_sizes & 1) else 2
    guid_idx = 4 if (heap_sizes & 2) else 2
    valid = struct.unpack_from("<Q", data, tbl_off + 8)[0]
    p = tbl_off + 24
    counts: dict[int, int] = {}
    for tid in range(64):
        if valid & (1 << tid):
            if p + 4 > len(data):
                return []
            counts[tid] = struct.unpack_from("<I", data, p)[0]
            p += 4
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
        if name_i == 0:
            continue
        ne = data.find(b"\x00", str_off + name_i)
        if ne < 0:
            continue
        name = data[str_off + name_i:ne].decode("utf-8", "ignore")
        if not name or name == "<Module>" or name.startswith("<"):
            continue
        if ns_i:
            nse = data.find(b"\x00", str_off + ns_i)
            if nse > str_off + ns_i:
                ns = data[str_off + ns_i:nse].decode("utf-8", "ignore")
                out.append(f"{ns}.{name}")
                continue
        out.append(name)
    return out


def extract_decompiled_type(uri: str) -> str | None:
    """Extract fully-qualified type name from a csharp-ls decompiled metadata URI."""
    if not uri.startswith("csharp:"):
        return None
    match = _DECOMPILED_RE.search(unquote(uri))
    return match.group(1) if match else None


class TypeIndex:
    """Lazy, mtime-cached map from C# type names to Unity assembly/project names."""

    def __init__(self) -> None:
        self._dll_cache: dict[Path, tuple[int, int, list[str]]] = {}
        self._exact: dict[str, set[str]] = {}
        self._base: dict[str, set[str]] = {}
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
        self._exact = exact
        self._base = base
        self._indexed_keys = sig_tuple

    def lookup(self, full_type: str, project_dlls: dict[str, Path]) -> set[str]:
        """Find candidate project names defining `full_type` (handles generics & nested types)."""
        self._refresh(project_dlls)
        candidates = [full_type]
        # Strip generic suffixes like Foo<T> or Foo`1 and walk up nested outer types.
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
