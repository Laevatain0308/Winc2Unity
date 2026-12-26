"""On-demand LSP orchestrator for Unity projects backed by csharp-ls."""
from __future__ import annotations

from dataclasses import dataclass
import itertools
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import unquote, urlparse

from hover import HoverEnhancer
from metadata import TypeIndex, extract_decompiled_type
from workspace import UnityWorkspace

_WATCHED_EXTS = (".csproj", ".sln", ".slnx")
_CROSS_ASM_METHODS = frozenset(
    {
        "textDocument/references",
        "textDocument/implementation",
        "textDocument/prepareRename",
        "textDocument/rename",
    }
)
_DEF_METHODS = frozenset(
    {
        "textDocument/definition",
        "textDocument/typeDefinition",
        "textDocument/implementation",
    }
)


def uri_to_path(uri: str) -> Path | None:
    if not uri or not uri.startswith("file://"):
        return None
    parsed = urlparse(uri)
    raw = unquote(parsed.path)
    if not raw:
        return None
    return Path(raw).resolve()


def _utf16_offset_to_index(line: str, utf16_col: int) -> int:
    if utf16_col <= 0:
        return 0
    raw = line.encode("utf-16-le")
    byte_col = min(utf16_col * 2, len(raw))
    return len(raw[:byte_col].decode("utf-16-le", errors="ignore"))


def _pos_to_offset(text: str, line: int, character: int) -> int:
    if line <= 0:
        first_end = text.find("\n")
        seg = text if first_end < 0 else text[:first_end]
        return _utf16_offset_to_index(seg.rstrip("\r"), character)
    lines = text.splitlines(keepends=True)
    if line >= len(lines):
        return len(text)
    offset = sum(len(lines[i]) for i in range(line))
    seg = lines[line].rstrip("\r\n")
    return offset + _utf16_offset_to_index(seg, character)


def apply_content_changes(text: str, changes: list[dict[str, Any]]) -> str:
    """Apply LSP incremental (UTF-16) or full contentChanges to `text`."""
    for change in changes:
        rng = change.get("range")
        new_text = change.get("text", "")
        if rng is None:
            text = new_text
        else:
            start = _pos_to_offset(text, rng["start"]["line"], rng["start"]["character"])
            end = _pos_to_offset(text, rng["end"]["line"], rng["end"]["character"])
            text = text[:start] + new_text + text[end:]
    return text


class _RawFdStream:
    """Minimal readline/read wrapper over os.read to avoid BufferedReader shutdown races."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._buf = bytearray()

    def _fill(self) -> bool:
        try:
            chunk = os.read(self._fd, 8192)
        except OSError:
            return False
        if not chunk:
            return False
        self._buf.extend(chunk)
        return True

    def readline(self) -> bytes:
        while True:
            idx = self._buf.find(b"\n")
            if idx >= 0:
                out = bytes(self._buf[: idx + 1])
                del self._buf[: idx + 1]
                return out
            if not self._fill():
                out = bytes(self._buf)
                self._buf.clear()
                return out

    def read(self, n: int) -> bytes:
        while len(self._buf) < n:
            if not self._fill():
                break
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def read_rpc_message(stream) -> dict[str, Any] | None:
    headers: dict[bytes, bytes] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        if b":" not in line:
            continue
        key, value = line.split(b":", 1)
        headers[key.strip().lower()] = value.strip()
    length_raw = headers.get(b"content-length")
    if not length_raw:
        return None
    length = int(length_raw)
    body = stream.read(length)
    if len(body) < length:
        return None
    return json.loads(body)


def write_rpc_message(stream, message: dict[str, Any]) -> None:
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
    stream.flush()


@dataclass
class OpenDoc:
    uri: str
    language_id: str
    version: int
    text: str
    dirty: bool = False


class DocumentStore:
    """Tracks open editor documents and unsaved edits across backend swaps."""

    def __init__(self) -> None:
        self._docs: dict[str, OpenDoc] = {}

    def did_open(self, params: dict[str, Any]) -> OpenDoc | None:
        td = params.get("textDocument") or {}
        uri = td.get("uri")
        if not uri:
            return None
        doc = OpenDoc(
            uri=uri,
            language_id=td.get("languageId", "csharp"),
            version=int(td.get("version", 1)),
            text=td.get("text", ""),
            dirty=False,
        )
        self._docs[uri] = doc
        return doc

    def did_change(self, params: dict[str, Any]) -> None:
        td = params.get("textDocument") or {}
        uri = td.get("uri")
        doc = self._docs.get(uri)
        if doc is None:
            return
        doc.version = int(td.get("version", doc.version + 1))
        doc.text = apply_content_changes(doc.text, params.get("contentChanges") or [])
        doc.dirty = True

    def did_save(self, params: dict[str, Any]) -> None:
        td = params.get("textDocument") or {}
        doc = self._docs.get(td.get("uri"))
        if doc is not None:
            if "text" in params and isinstance(params["text"], str):
                doc.text = params["text"]
            doc.dirty = False

    def did_close(self, params: dict[str, Any]) -> None:
        td = params.get("textDocument") or {}
        self._docs.pop(td.get("uri"), None)

    def dirty_paths(self) -> set[Path]:
        out: set[Path] = set()
        for doc in self._docs.values():
            if doc.dirty:
                p = uri_to_path(doc.uri)
                if p is not None:
                    out.add(p)
        return out

    def open_paths(self) -> list[Path]:
        out: list[Path] = []
        for doc in self._docs.values():
            p = uri_to_path(doc.uri)
            if p is not None:
                out.append(p)
        return out

    def all_docs(self) -> list[OpenDoc]:
        return list(self._docs.values())


class ChildServer:
    """Manages a single csharp-ls child process with synchronous RPC helpers."""

    def __init__(
        self,
        server: Path,
        slnx: Path,
        cwd: Path,
        on_server_message,
    ) -> None:
        self.server = server
        self.slnx = slnx
        self.cwd = cwd
        self._on_server_message = on_server_message
        self._write_lock = threading.Lock()
        self._seq = itertools.count(1)
        self._pending: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._load_cond = threading.Condition()
        self._loaded = False
        self._closed = False

        args = [str(server), "--solution", str(slnx), "--features", "metadata-uris"]
        self.proc = subprocess.Popen(
            args,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self.proc.stdout is not None
        try:
            while True:
                msg = read_rpc_message(self.proc.stdout)
                if msg is None:
                    break
                if "method" in msg:
                    if msg["method"] == "window/logMessage":
                        text = (msg.get("params") or {}).get("message", "")
                        if "Finished loading solution" in text or "Solution could not be loaded" in text:
                            with self._load_cond:
                                self._loaded = True
                                self._load_cond.notify_all()
                    self._on_server_message(self, msg)
                elif "id" in msg:
                    entry = self._pending.pop(msg["id"], None)
                    if entry is not None:
                        ev, box = entry
                        box.append(msg)
                        ev.set()
        finally:
            self._closed = True
            with self._load_cond:
                self._loaded = True
                self._load_cond.notify_all()
            for ev, box in list(self._pending.values()):
                box.append(
                    {
                        "jsonrpc": "2.0",
                        "error": {"code": -32001, "message": "csharp-ls exited unexpectedly"},
                    }
                )
                ev.set()
            self._pending.clear()

    def send(self, msg: dict[str, Any]) -> None:
        if self._closed or self.proc.stdin is None:
            return
        with self._write_lock:
            try:
                write_rpc_message(self.proc.stdin, msg)
            except OSError:
                self._closed = True

    def notify(self, method: str, params: Any = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)

    def call(self, method: str, params: Any = None, timeout: float = 120.0) -> dict[str, Any]:
        req_id = next(self._seq)
        ev = threading.Event()
        box: list[dict[str, Any]] = []
        self._pending[req_id] = (ev, box)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)
        if not ev.wait(timeout):
            self._pending.pop(req_id, None)
            return {
                "jsonrpc": "2.0",
                "error": {"code": -32002, "message": f"Request {method} timed out"},
            }
        return box[0]

    def wait_loaded(self, timeout: float = 60.0) -> bool:
        with self._load_cond:
            return self._load_cond.wait_for(lambda: self._loaded, timeout=timeout)

    def stop(self, already_shutdown: bool = False) -> None:
        if self.proc.poll() is not None:
            return
        if not already_shutdown:
            try:
                self.call("shutdown", timeout=2.0)
                self.notify("exit")
            except Exception:
                pass
        try:
            self.proc.wait(timeout=2.0)
        except Exception:
            pass
        if self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=1.0)
            except Exception:
                self.proc.kill()


def _extract_uris(result: Any) -> list[str]:
    if not result:
        return []
    items = result if isinstance(result, list) else [result]
    uris: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uri = item.get("uri") or item.get("targetUri")
        if isinstance(uri, str):
            uris.append(uri)
    return uris


def _filter_metadata_uris(result: Any) -> Any:
    """Strip csharp:/ decompiled URIs so standard LSP clients never receive unknown schemes."""
    if not result:
        return result
    if isinstance(result, dict):
        uri = result.get("uri") or result.get("targetUri")
        return None if isinstance(uri, str) and uri.startswith("csharp:") else result
    if isinstance(result, list):
        kept = [
            item
            for item in result
            if not (
                isinstance(item, dict)
                and isinstance(item.get("uri") or item.get("targetUri"), str)
                and (item.get("uri") or item.get("targetUri")).startswith("csharp:")
            )
        ]
        return kept
    return result


class UnityLspProxy:
    """Stdio LSP proxy performing DLL reuse and on-demand assembly promotion."""

    def __init__(
        self,
        root: Path,
        server: Path,
        cache_dir: Path,
        mode: str = "auto",
        in_stream=None,
        out_stream=None,
    ) -> None:
        self.root = root.resolve()
        self.server = server
        self.cache_dir = cache_dir
        self.mode = mode
        self.in_stream = in_stream if in_stream is not None else _RawFdStream(sys.stdin.fileno())
        self.out_stream = out_stream if out_stream is not None else sys.stdout.buffer
        self._out_lock = threading.Lock()

        self.workspace = UnityWorkspace(self.root)
        self.docs = DocumentStore()
        self.type_index = TypeIndex()
        self.hover_enhancer = HoverEnhancer(self.workspace, self.type_index)

        self.active_projects: set[str] = set()
        self.slnx_path: Path | None = None
        self.child: ChildServer | None = None
        self.generation = 0
        self._diag_gen: dict[str, int] = {}

        self._init_params: dict[str, Any] = {}
        self._cached_config: dict[str, Any] = {}
        self._registered_watchers = False
        self._client_metadata_uris = False
        self._deferred_initialized = False
        self._shutdown_requested = False
        self._incoming: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._client_pending: dict[Any, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._client_req_seq = itertools.count(100000)

    def _send_to_client(self, msg: dict[str, Any]) -> None:
        with self._out_lock:
            try:
                write_rpc_message(self.out_stream, msg)
            except OSError:
                pass

    def _handle_child_message(self, child: ChildServer, msg: dict[str, Any]) -> None:
        # Drop notifications/requests from a retired child after swap.
        if child is not self.child and self.child is not None:
            if "id" in msg:
                child.send({"jsonrpc": "2.0", "id": msg["id"], "result": None})
            return

        method = msg.get("method", "")
        is_request = "id" in msg

        # Handle server-to-client requests cleanly (transparently during swaps).
        if is_request:
            req_id = msg["id"]
            if method == "workspace/configuration":
                items = (msg.get("params") or {}).get("items") or []
                if self.generation == 1 and not self._cached_config:
                    resp = self._forward_server_request_to_client(method, msg.get("params"))
                    result = resp.get("result")
                    if isinstance(result, list):
                        self._cached_config["items"] = result
                        child.send({"jsonrpc": "2.0", "id": req_id, "result": result})
                        return
                cached = self._cached_config.get("items")
                if isinstance(cached, list) and len(cached) == len(items):
                    value = cached
                else:
                    value = [{} for _ in items]
                child.send({"jsonrpc": "2.0", "id": req_id, "result": value})
                return
            if method == "client/registerCapability":
                if not self._registered_watchers:
                    self._registered_watchers = True
                    resp = self._forward_server_request_to_client(method, msg.get("params"))
                    child.send({"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")})
                else:
                    child.send({"jsonrpc": "2.0", "id": req_id, "result": None})
                return
            if method == "window/workDoneProgress/create":
                if self.generation == 1:
                    resp = self._forward_server_request_to_client(method, msg.get("params"))
                    child.send({"jsonrpc": "2.0", "id": req_id, "result": resp.get("result")})
                else:
                    child.send({"jsonrpc": "2.0", "id": req_id, "result": None})
                return
            # Forward any other server-to-client request normally.
            resp = self._forward_server_request_to_client(method, msg.get("params"))
            out: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
            if "error" in resp:
                out["error"] = resp["error"]
            else:
                out["result"] = resp.get("result")
            child.send(out)
            return

        # Notifications from child -> client.
        if method == "$/progress" and self.generation > 1:
            return
        self._send_to_client(msg)

    def _forward_server_request_to_client(
        self, method: str, params: Any, timeout: float = 10.0
    ) -> dict[str, Any]:
        proxy_id = f"winc-unity-{next(self._client_req_seq)}"
        ev = threading.Event()
        box: list[dict[str, Any]] = []
        self._client_pending[proxy_id] = (ev, box)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": proxy_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send_to_client(payload)
        if not ev.wait(timeout):
            self._client_pending.pop(proxy_id, None)
            return {"result": None}
        return box[0]

    def _materialize_and_start_child(
        self, target_active: set[str], replay_docs: bool
    ) -> dict[str, Any]:
        dirty = self.docs.dirty_paths()
        slnx, final_active = self.workspace.materialize_solution(
            target_active, self.cache_dir, dirty_files=dirty, rewrite_dlls=True
        )
        old_child = self.child
        self.child = None
        if old_child is not None:
            old_child.stop()

        self.generation += 1
        self.hover_enhancer.invalidate_generation()
        self.slnx_path = slnx
        self.active_projects = set(final_active)

        child = ChildServer(
            server=self.server,
            slnx=slnx,
            cwd=self.root,
            on_server_message=self._handle_child_message,
        )
        self.child = child
        init_resp = child.call("initialize", self._init_params)

        if replay_docs:
            child.notify("initialized", {})
            for doc in self.docs.all_docs():
                child.notify(
                    "textDocument/didOpen",
                    {
                        "textDocument": {
                            "uri": doc.uri,
                            "languageId": doc.language_id,
                            "version": doc.version,
                            "text": doc.text,
                        }
                    },
                )
            child.wait_loaded(timeout=60.0)
        return init_resp

    def _promote_projects(self, extra: set[str]) -> bool:
        """Promote `extra` projects into the live solution and swap child cleanly."""
        missing = {p for p in extra if p in self.workspace.projects_by_name} - self.active_projects
        if not missing:
            return False
        new_active = self.active_projects | missing
        self._materialize_and_start_child(new_active, replay_docs=True)
        return True

    def _reload_from_disk(self) -> None:
        """Refresh Unity .sln/.csproj graph after external project edits and swap child."""
        self.workspace.refresh()
        kept = self.active_projects & set(self.workspace.projects_by_name)
        for path in self.docs.open_paths():
            kept.update(self.workspace.projects_for_file(path))
        if not kept:
            kept = self.workspace.choose_initial_active(self.mode, self.docs.open_paths())
        self._materialize_and_start_child(kept, replay_docs=True)

    def _resolve_projects_for_uris(self, uris: list[str]) -> set[str]:
        found: set[str] = set()
        deferred_dlls: dict[str, Path] | None = None
        for uri in uris:
            if uri.startswith("file://"):
                p = uri_to_path(uri)
                if p is not None:
                    found.update(self.workspace.projects_for_file(p))
            elif uri.startswith("csharp:"):
                full_type = extract_decompiled_type(uri)
                if full_type:
                    if deferred_dlls is None:
                        deferred_dlls = self.workspace.dll_map()
                    found.update(self.type_index.lookup(full_type, deferred_dlls))
        return found

    def _ensure_cross_assembly_loaded(self, params: dict[str, Any]) -> None:
        """Guarantee all relevant reverse-dependent editable projects are loaded."""
        assert self.child is not None
        td = params.get("textDocument") or {}
        req_uri = td.get("uri", "")
        req_path = uri_to_path(req_uri)
        req_projects = set(self.workspace.projects_for_file(req_path)) if req_path else set()
        req_is_package = bool(req_projects) and not any(
            self.workspace.projects_by_name[p].is_editable for p in req_projects
        )

        # Resolve the declaring symbol's assembly via a fast local definition lookup.
        def_resp = self.child.call(
            "textDocument/definition",
            {"textDocument": {"uri": req_uri}, "position": params.get("position")},
            timeout=30.0,
        )
        decl_projects = self._resolve_projects_for_uris(_extract_uris(def_resp.get("result")))

        needed: set[str] = set()
        if decl_projects:
            for decl in decl_projects:
                rev = self.workspace.reverse_closure(decl)
                # Always load every editable project that transitively depends on decl.
                needed.update(rev & self.workspace.editable_projects)
                if self.workspace.projects_by_name[decl].is_editable or req_is_package:
                    needed.add(decl)
        else:
            # UnityEngine / BCL symbol: ensure all editable user projects are searchable.
            needed.update(self.workspace.editable_projects)

        if needed - self.active_projects:
            self._promote_projects(needed)

    def _finish_deferred_initialized(self) -> None:
        if not self._deferred_initialized:
            return
        self._deferred_initialized = False
        assert self.child is not None
        # Materialize the exact initial active set before telling csharp-ls to load the solution.
        open_paths = self.docs.open_paths()
        initial = self.workspace.choose_initial_active(self.mode, open_paths)
        dirty = self.docs.dirty_paths()
        _, final_active = self.workspace.materialize_solution(
            initial, self.cache_dir, dirty_files=dirty, rewrite_dlls=True
        )
        self.active_projects = set(final_active)
        self.child.notify("initialized", {})
        for doc in self.docs.all_docs():
            self.child.notify(
                "textDocument/didOpen",
                {
                    "textDocument": {
                        "uri": doc.uri,
                        "languageId": doc.language_id,
                        "version": doc.version,
                        "text": doc.text,
                    }
                },
            )

    def _client_reader_loop(self) -> None:
        while True:
            msg = read_rpc_message(self.in_stream)
            if msg is None:
                self._incoming.put(None)
                break
            # Route client responses to pending server-to-client requests immediately!
            if "method" not in msg and "id" in msg and msg["id"] in self._client_pending:
                entry = self._client_pending.pop(msg["id"], None)
                if entry is not None:
                    ev, box = entry
                    box.append(msg)
                    ev.set()
                continue
            self._incoming.put(msg)

    def run(self) -> None:
        reader = threading.Thread(target=self._client_reader_loop, daemon=True)
        reader.start()
        try:
            while True:
                timeout = 0.08 if self._deferred_initialized else None
                try:
                    msg = self._incoming.get(timeout=timeout)
                except queue.Empty:
                    self._finish_deferred_initialized()
                    continue
                if msg is None:
                    break
                self._dispatch_client_message(msg)
                if self._shutdown_requested and msg.get("method") == "exit":
                    break
        finally:
            if self.child is not None:
                self.child.stop(already_shutdown=self._shutdown_requested)

    def _dispatch_client_message(self, msg: dict[str, Any]) -> None:
        method = msg.get("method", "")
        params = msg.get("params")
        req_id = msg.get("id")
        is_request = "id" in msg

        if method == "initialize":
            self._init_params = params or {}
            # Start child immediately with default active set; in lazy mode we can refine
            # Active.slnx before forwarding `initialized` once the first `didOpen` arrives!
            initial = self.workspace.choose_initial_active(self.mode)
            resp = self._materialize_and_start_child(initial, replay_docs=False)
            out: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
            if "error" in resp:
                out["error"] = resp["error"]
            else:
                out["result"] = resp.get("result")
            self._send_to_client(out)
            return

        if method == "initialized":
            if self.workspace.should_defer_editable(self.mode):
                # Hold `initialized` briefly (<=80ms) so the first `didOpen` picks the exact project.
                self._deferred_initialized = True
            else:
                assert self.child is not None
                self.child.notify("initialized", params or {})
            return

        if method == "shutdown":
            self._finish_deferred_initialized()
            self._shutdown_requested = True
            resp = self.child.call("shutdown", params) if self.child else {"result": None}
            out = {"jsonrpc": "2.0", "id": req_id}
            if "error" in resp:
                out["error"] = resp["error"]
            else:
                out["result"] = resp.get("result")
            self._send_to_client(out)
            return

        if method == "exit":
            if self.child is not None:
                self.child.notify("exit")
            return

        if method == "textDocument/didOpen":
            doc = self.docs.did_open(params or {})
            if self._deferred_initialized:
                self._finish_deferred_initialized()
                return
            assert self.child is not None
            if doc is not None:
                p = uri_to_path(doc.uri)
                if p is not None:
                    owners = set(self.workspace.projects_for_file(p))
                    if owners and not (owners <= self.active_projects):
                        # Promoting reloads child and replays all open docs including this one.
                        self._promote_projects(owners)
                        return
            self.child.notify(method, params)
            return

        # Any other request/notification forces deferred `initialized` to flush first.
        if self._deferred_initialized:
            self._finish_deferred_initialized()

        assert self.child is not None

        if method == "textDocument/didChange":
            self.docs.did_change(params or {})
            self.child.notify(method, params)
            return

        if method == "textDocument/didSave":
            self.docs.did_save(params or {})
            self.child.notify(method, params)
            return

        if method == "textDocument/didClose":
            self.docs.did_close(params or {})
            self.child.notify(method, params)
            return

        if method == "workspace/didChangeWatchedFiles":
            changes = (params or {}).get("changes") or []
            needs_reload = False
            for ch in changes:
                uri = ch.get("uri", "")
                low = uri.lower()
                if low.endswith(_WATCHED_EXTS):
                    needs_reload = True
                    break
                if low.endswith(".cs") and ch.get("type") in (1, 3):
                    # Created or deleted .cs file inside workspace.
                    needs_reload = True
                    break
            if needs_reload:
                try:
                    self._reload_from_disk()
                except Exception:
                    self.child.notify(method, params)
                return
            self.child.notify(method, params)
            return

        if not is_request:
            self.child.notify(method, params)
            return

        # --- Request handling ---
        if method == "textDocument/hover" and isinstance(params, dict):
            resp = self.child.call(method, params)
            if "result" in resp and resp["result"]:
                td_uri = (params.get("textDocument") or {}).get("uri", "")
                pos_param = params.get("position") or {}
                open_doc = self.docs._docs.get(td_uri)
                doc_text = open_doc.text if open_doc is not None else ""
                doc_ver = open_doc.version if open_doc is not None else 0

                def _def_lookup() -> list[dict[str, Any]]:
                    d_resp = self.child.call(
                        "textDocument/definition",
                        {"textDocument": {"uri": td_uri}, "position": pos_param},
                        timeout=10.0,
                    )
                    res = d_resp.get("result")
                    if not res:
                        return []
                    return res if isinstance(res, list) else [res]

                enhanced = self.hover_enhancer.enhance(
                    resp["result"],
                    generation=self.generation,
                    doc_uri=td_uri,
                    doc_version=doc_ver,
                    position=pos_param,
                    doc_text=doc_text,
                    active_projects=self.active_projects,
                    definition_lookup=_def_lookup,
                )
                resp = dict(resp, result=enhanced)
            self._send_reply(req_id, resp)
            return

        if method == "textDocument/diagnostic" and isinstance(params, dict):
            uri = (params.get("textDocument") or {}).get("uri", "")
            if self._diag_gen.get(uri) != self.generation and "previousResultId" in params:
                params = {k: v for k, v in params.items() if k != "previousResultId"}
            self._diag_gen[uri] = self.generation
            resp = self.child.call(method, params)
            self._send_reply(req_id, resp)
            return

        if method in _CROSS_ASM_METHODS and isinstance(params, dict):
            self._ensure_cross_assembly_loaded(params)
            resp = self.child.call(method, params)
            if "result" in resp and not self._client_metadata_uris:
                resp = dict(resp, result=_filter_metadata_uris(resp["result"]))
            self._send_reply(req_id, resp)
            return

        if method in _DEF_METHODS and isinstance(params, dict):
            resp = self.child.call(method, params)
            result = resp.get("result")
            uris = _extract_uris(result)
            meta_uris = [u for u in uris if u.startswith("csharp:")]
            if meta_uris:
                target_projects = self._resolve_projects_for_uris(meta_uris)
                if target_projects - self.active_projects:
                    self._promote_projects(target_projects)
                    resp = self.child.call(method, params)
            if "result" in resp and not self._client_metadata_uris:
                resp = dict(resp, result=_filter_metadata_uris(resp["result"]))
            self._send_reply(req_id, resp)
            return

        resp = self.child.call(method, params)
        self._send_reply(req_id, resp)

    def _send_reply(self, req_id: Any, resp: dict[str, Any]) -> None:
        out: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
        if "error" in resp:
            out["error"] = resp["error"]
        else:
            out["result"] = resp.get("result")
        self._send_to_client(out)


def run_proxy(root: Path, server: Path, cache_dir: Path, mode: str = "auto") -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    proxy = UnityLspProxy(root=root, server=server, cache_dir=cache_dir, mode=mode)
    proxy.run()
