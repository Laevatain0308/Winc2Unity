#!/usr/bin/env python3
"""S1 end-to-end LSP verification for winc-unity-shader-lsp.

Tests:
1. Dual-tab reverse variant switching isolation (0 cross-contamination across
   completion, definition, semanticTokens, inactiveRegions, and DXC diagnostics).
2. Real MMD4Unity project: 20 contexts, OFF -> A -> OFF completion/F12/hover/
   semanticTokens/inactiveRegions/DXC diagnostics + #pragma vertex & #include F12.
3. Real LaevatainRenderPipeline project: include_with_pragmas discovery, automatic
   LitInput.hlsl preamble injection, derived macro REQUIRES_TANGENT_SPACE_VIEW_DIR_INTERPOLATOR,
   5-state OFF -> A -> A+P -> P -> OFF + #pragma vertex F12.
"""

import json
import os
import queue
import statistics
import subprocess
import sys
import threading
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BIN = ROOT / "shader-lsp/target/release/winc-unity-shader-lsp"
PROJECTS = Path(os.getenv("UNITY_PROJECTS", Path.home() / "Documents/Unity/Project"))
OWNSELF_DLL = ROOT / ".tools/ownself/ShaderLab.LanguageServer.dll"
if not OWNSELF_DLL.is_file():
    OWNSELF_DLL = ROOT / ".local/s0/own/src/ShaderLab.LanguageServer/bin/Release/net10.0/ShaderLab.LanguageServer.dll"

TOKEN_TYPES = [
    "namespace",
    "type",
    "parameter",
    "variable",
    "property",
    "field",
    "function",
    "builtinType",
    "macro",
    "keyword",
    "attribute",
    "comment",
    "controlKeyword",
]


def pos_of(text: str, needle: str, delta: int = 0) -> dict:
    idx = text.index(needle) + delta
    line = text.count("\n", 0, idx)
    col = len(text[:idx].rsplit("\n", 1)[-1])
    return {"line": line, "character": col}


def decode_semantic_tokens(data: list[int]) -> list[tuple[int, int, int, str, int]]:
    out = []
    line = 0
    col = 0
    for i in range(0, len(data) - 4, 5):
        dl, dc, ln, ty, mods = data[i : i + 5]
        line += dl
        col = dc if dl > 0 else col + dc
        tname = TOKEN_TYPES[ty] if ty < len(TOKEN_TYPES) else f"t{ty}"
        out.append((line, col, ln, tname, mods))
    return out


class LspClient:
    def __init__(self, workspace_root: Path):
        env = os.environ.copy()
        if "WINC_SHADER_OWNSELF" not in env and OWNSELF_DLL.is_file():
            env["WINC_SHADER_OWNSELF"] = str(OWNSELF_DLL)
        self.p = subprocess.Popen(
            [str(BIN)],
            cwd=workspace_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.seq = 0
        self.inbox: queue.Queue = queue.Queue()
        self.diags: dict[str, list[dict]] = {}
        self.diag_events: dict[str, int] = {}
        self.inactive: dict[str, list[dict]] = {}
        self.doc_contexts: dict[str, list[dict]] = {}
        self.semantic_refreshes = 0
        self.stderr_lines: list[str] = []
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._stderr_reader, daemon=True).start()

    def _stderr_reader(self):
        for line in self.p.stderr:
            self.stderr_lines.append(line.decode("utf-8", "replace").rstrip())

    def _reader(self):
        try:
            while True:
                size = None
                while True:
                    line = self.p.stdout.readline()
                    if not line:
                        return
                    if not line.strip():
                        break
                    if line.lower().startswith(b"content-length:"):
                        size = int(line.split(b":", 1)[1].strip())
                if size is None:
                    return
                body = self.p.stdout.read(size)
                if len(body) < size:
                    return
                self.inbox.put(json.loads(body))
        finally:
            self.inbox.put(None)

    def send(self, **msg):
        payload = json.dumps({"jsonrpc": "2.0", **msg}).encode("utf-8")
        self.p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(payload) + payload)
        self.p.stdin.flush()

    def _handle_incoming(self, msg: dict):
        if "method" not in msg:
            return False
        method = msg["method"]
        params = msg.get("params") or {}
        if "id" in msg:
            if method == "workspace/semanticTokens/refresh":
                self.semantic_refreshes += 1
            self.send(id=msg["id"], result=None)
            return True
        if method == "textDocument/publishDiagnostics":
            uri = params["uri"]
            self.diags[uri] = params.get("diagnostics", [])
            self.diag_events[uri] = self.diag_events.get(uri, 0) + 1
        elif method == "textDocument/inactiveRegions":
            uri = params["textDocument"]["uri"]
            self.inactive[uri] = params.get("regions", [])
        elif method == "winc/documentContext":
            td = params.get("textDocument") or {}
            uri = td.get("uri") or params.get("uri")
            if uri:
                self.doc_contexts[uri] = params.get("items", [])
        return True

    def call(self, method: str, params=None, timeout: float = 20.0):
        self.seq += 1
        req_id = self.seq
        self.send(id=req_id, method=method, params=params)
        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.01, deadline - time.monotonic())
            msg = self.inbox.get(timeout=rem)
            if msg is None:
                raise RuntimeError(f"Server exited while waiting for {method}; stderr={self.stderr_lines}")
            if self._handle_incoming(msg):
                continue
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"LSP error for {method}: {msg['error']}")
                return msg.get("result")

    def wait_for_diag(self, uri: str, prev_count: int, timeout: float = 10.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while self.diag_events.get(uri, 0) <= prev_count:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"Timed out waiting for diagnostics on {uri}")
            try:
                msg = self.inbox.get(timeout=min(0.2, rem))
                if msg is None:
                    raise RuntimeError("Server exited while waiting for diagnostics")
                self._handle_incoming(msg)
            except queue.Empty:
                pass
        return self.diags.get(uri, [])

    def drain(self, seconds: float = 0.15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                msg = self.inbox.get(timeout=max(0.01, end - time.monotonic()))
                if msg is None:
                    break
                self._handle_incoming(msg)
            except queue.Empty:
                break

    def close(self):
        try:
            self.call("shutdown", None, timeout=5.0)
            self.send(method="exit", params=None)
            self.p.stdin.close()
            self.p.wait(timeout=5)
        finally:
            if self.p.poll() is None:
                self.p.terminate()
                self.p.wait(timeout=5)


def init_client(root: Path) -> LspClient:
    c = LspClient(root)
    res = c.call(
        "initialize",
        {
            "processId": os.getpid(),
            "rootUri": root.as_uri(),
            "capabilities": {
                "workspace": {"semanticTokens": {"refreshSupport": True}},
                "textDocument": {
                    "completion": {"completionItem": {"snippetSupport": True}},
                    "inactiveRegionsCapabilities": {"inactiveRegions": True}
                },
                "experimental": {
                    "documentContext": True
                },
            },
        },
    )
    assert res["serverInfo"]["name"] == "winc-unity-shader-lsp"
    c.send(method="initialized", params={})
    return c


def completion_labels(res) -> list[str]:
    items = res["items"] if isinstance(res, dict) else (res or [])
    return sorted({i["label"] for i in items})


def test_dual_tab_isolation():
    print("\n=== [1] Dual-Tab Reverse Variant Switching Isolation ===")
    root = PROJECTS / "MMD4Unity"
    file0 = (root / "Assets/MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl").resolve()
    file1 = (root / "Assets/MMDLocal/EndField/Shaders/Includes/EndfieldShadowDepthPass.hlsl").resolve()
    uri0 = file0.as_uri()
    uri1 = file1.as_uri()

    def make_buf(entry_name: str) -> str:
        return f"""struct MmdDepthAttributes {{
    float4 positionOS : POSITION;
#if defined(_ALPHATEST_ON)
    float2 uv : TEXCOORD0;
#endif
}};
float4 {entry_name}(MmdDepthAttributes input) : SV_POSITION {{
#if defined(_ALPHATEST_ON)
    float2 bad = input.s0Missing;
    float2 ok = input.uv;
#endif
    return input.positionOS;
}}
"""

    c = init_client(root)
    try:
        status = c.call("workspace/executeCommand", {"command": "winc.shader.status", "arguments": []})
        print("  status:", status)
        assert status["ownselfAvailable"], "ownself must be available"
        assert status["dxcAvailable"], "Unity DXC must be available"

        # Query real upstream contexts for both unrelated HLSL files before opening in-memory test buffers
        ctxs1 = c.call("workspace/executeCommand", {"command": "winc.shader.listContexts", "arguments": [{"uri": uri1}]})
        ctx1_info = next((x for x in ctxs1["contexts"] if x.get("entryPoints")), None)
        if ctx1_info:
            entry1 = ctx1_info["entryPoints"][0]
            ctx1_id = ctx1_info["id"]
        else:
            # Fallback: open MmdLit.shader as an inline shader tab
            file1 = (root / "Assets/MMD/Runtime/Rendering/Shaders/MmdLit.shader").resolve()
            uri1 = file1.as_uri()
            entry1 = "MmdDepthVertex"
            ctx1_id = None

        buf0 = make_buf("MmdDepthVertex")
        buf1 = (
            make_buf(entry1)
            if ctx1_id is not None
            else (
                'Shader "Hidden/DualTab1" {\nSubShader {\nPass {\nName "DepthOnly"\nHLSLPROGRAM\n'
                "#pragma vertex MmdDepthVertex\n#pragma shader_feature_local _ALPHATEST_ON\n"
                + make_buf("MmdDepthVertex")
                + "ENDHLSL\n}\n}\n}\n"
            )
        )
        lang1 = "unity-hlsl" if ctx1_id is not None else "shaderlab"

        comp_pos0 = pos_of(buf0, "return input.positionOS", len("return input."))
        def_pos0 = pos_of(buf0, "input.uv", len("input."))
        uv_decl0 = pos_of(buf0, "float2 uv")["line"]

        comp_pos1 = pos_of(buf1, "return input.positionOS", len("return input."))
        def_pos1 = pos_of(buf1, "input.uv", len("input."))
        uv_decl1 = pos_of(buf1, "float2 uv")["line"]

        c.send(
            method="textDocument/didOpen",
            params={"textDocument": {"uri": uri0, "languageId": "unity-hlsl", "version": 1, "text": buf0}},
        )
        c.send(
            method="textDocument/didOpen",
            params={"textDocument": {"uri": uri1, "languageId": lang1, "version": 1, "text": buf1}},
        )
        c.call(
            "workspace/executeCommand",
            {"command": "winc.shader.setContext", "arguments": [{"uri": uri0, "contextId": "MmdClassic.shader:DepthOnly"}]},
        )
        if ctx1_id is not None:
            c.call(
                "workspace/executeCommand",
                {"command": "winc.shader.setContext", "arguments": [{"uri": uri1, "contextId": ctx1_id}]},
            )

        # Wait for initial DXC diagnostics on both docs
        c.drain(0.8)
        switch_ms = []
        warm_ms = []

        # Reverse alternating schedule: (tab0, tab1)
        schedule = [
            (False, False),
            (True, False),
            (True, True),
            (False, True),
            (False, False),
        ]
        for s0, s1 in schedule:
            prev0 = c.diag_events.get(uri0, 0)
            prev1 = c.diag_events.get(uri1, 0)
            t0 = time.perf_counter()
            c.call(
                "workspace/executeCommand",
                {
                    "command": "winc.shader.setVariant",
                    "arguments": [{"uri": uri0, "keywords": {"_ALPHATEST_ON": s0}}],
                },
            )
            c.call(
                "workspace/executeCommand",
                {
                    "command": "winc.shader.setVariant",
                    "arguments": [{"uri": uri1, "keywords": {"_ALPHATEST_ON": s1}}],
                },
            )
            # First completion after switch
            r0 = c.call(
                "textDocument/completion",
                {
                    "textDocument": {"uri": uri0},
                    "position": comp_pos0,
                    "context": {"triggerKind": 2, "triggerCharacter": "."},
                },
            )
            switch_ms.append((time.perf_counter() - t0) * 1000.0)
            tw = time.perf_counter()
            r1 = c.call(
                "textDocument/completion",
                {
                    "textDocument": {"uri": uri1},
                    "position": comp_pos1,
                    "context": {"triggerKind": 2, "triggerCharacter": "."},
                },
            )
            warm_ms.append((time.perf_counter() - tw) * 1000.0)

            d0 = c.wait_for_diag(uri0, prev0)
            d1 = c.wait_for_diag(uri1, prev1)

            for idx, (u, expected_on, comp_res, diags, dpos, udecl) in enumerate(
                [
                    (uri0, s0, r0, d0, def_pos0, uv_decl0),
                    (uri1, s1, r1, d1, def_pos1, uv_decl1),
                ]
            ):
                labels = completion_labels(comp_res)
                expected_labels = ["positionOS", "uv"] if expected_on else ["positionOS"]
                assert labels == expected_labels, f"Tab{idx} ({s0},{s1}) completion={labels} != {expected_labels}"

                # F12 on input.uv
                defn = c.call(
                    "textDocument/definition",
                    {"textDocument": {"uri": u}, "position": dpos},
                )
                if expected_on:
                    assert defn and isinstance(defn, list) and defn[0]["range"]["start"]["line"] == udecl, (
                        f"Tab{idx} expected definition on line {udecl}, got {defn}"
                    )
                else:
                    assert not defn, f"Tab{idx} OFF expected empty definition, got {defn}"

                # Semantic tokens: uv declaration line must NOT be `comment` when ON, and no tokens when OFF
                sem = c.call("textDocument/semanticTokens/full", {"textDocument": {"uri": u}})
                toks = decode_semantic_tokens(sem["data"])
                uv_line_toks = [t for t in toks if t[0] == udecl]
                if expected_on:
                    assert all(t[3] != "comment" for t in uv_line_toks), (
                        f"Tab{idx} ON had bogus comment token on uv decl: {uv_line_toks}"
                    )
                else:
                    assert uv_line_toks == [], f"Tab{idx} OFF should emit no tokens on inactive line: {uv_line_toks}"

                # inactiveRegions
                inact = c.inactive.get(u, [])
                has_uv_inactive = any(
                    r["start"]["line"] <= udecl <= r["end"]["line"] for r in inact
                )
                assert has_uv_inactive == (not expected_on), (
                    f"Tab{idx} inactiveRegions mismatch: expected_on={expected_on}, inact={inact}"
                )

                # Background Unity DXC diagnostics
                errs = [d for d in diags if d.get("severity") == 1]
                has_missing = any("s0Missing" in d["message"] for d in errs)
                assert has_missing == expected_on and len(errs) == int(expected_on), (
                    f"Tab{idx} ({s0},{s1}) DXC errs={errs}"
                )

            print(
                f"  [PASS] (tab0={s0}, tab1={s1}) | comp0={completion_labels(r0)} comp1={completion_labels(r1)} | "
                f"dxc_errs=({len([d for d in d0 if d.get('severity')==1])},{len([d for d in d1 if d.get('severity')==1])})"
            )

        assert c.semantic_refreshes >= 5, f"Expected semanticTokens/refresh calls, got {c.semantic_refreshes}"
        print(
            f"  [PASS] Dual-tab 5-step isolation 100% clean | "
            f"switch+comp median={statistics.median(switch_ms):.2f}ms | warm comp median={statistics.median(warm_ms):.2f}ms"
        )
    finally:
        c.close()


def test_hover_dependencies():
    """An unsaved header alone can change the meaning of a local-looking field."""
    root = PROJECTS / "MMD4Unity"
    folder = root / "Assets/MMD/Runtime/Rendering/Shaders"
    uri = (folder / "MmdCommon.hlsl").as_uri()
    header = (folder / "MmdInput.hlsl").as_uri()
    source = '''#include "MmdInput.hlsl"
struct LocalInput {
    float4 payload : POSITION;
};
float4 MmdDepthVertex(LocalInput input) : SV_POSITION {
    return input.payload;
}
'''
    c = init_client(root)
    try:
        def update(target, version, text):
            td = {"uri": target, "version": version}
            if version == 1:
                c.send(method="textDocument/didOpen", params={"textDocument": {
                    **td, "languageId": "unity-hlsl", "text": text}})
            else:
                c.send(method="textDocument/didChange", params={
                    "textDocument": td, "contentChanges": [{"text": text}]})

        def check(text, expected):
            errors = c.wait_for_diag(uri, previous)
            assert not any(d.get("severity") == 1 for d in errors), errors
            card = c.call("textDocument/hover", {"textDocument": {"uri": uri},
                          "position": pos_of(text, "input.payload", len("input."))})
            assert expected + " payload" in str(card), card

        previous = 0
        update(header, 1, "\n")
        update(uri, 1, source)
        c.call("workspace/executeCommand", {"command": "winc.shader.setContext",
               "arguments": [{"uri": uri, "contextId": "MmdClassic.shader:DepthOnly"}]})
        check(source, "float4")
        for version, (macro, expected) in enumerate([("#define float4 half4\n", "half4"),
                                                     ("\n", "float4")], 2):
            previous = c.diag_events.get(uri, 0)
            update(header, version, macro)
            check(source, expected)

        external = '#include "MmdInput.hlsl"\nfloat4 MmdDepthVertex(HeaderInput input) : SV_POSITION { return input.payload; }\n'
        for version, ty in enumerate(("float4", "half4"), 4):
            previous = c.diag_events.get(uri, 0)
            update(header, version, f"struct HeaderInput {{ {ty} payload : POSITION; }};\n")
            if version == 4:
                update(uri, 2, external)
            check(external, ty)
        generated = source.replace("float4 payload", "DECL_FIELD")
        for version, ty in enumerate(("float4", "half4"), 6):
            previous = c.diag_events.get(uri, 0)
            update(header, version, f"#define DECL_FIELD {ty} payload\n")
            if version == 6:
                update(uri, 3, generated)
            check(generated, ty)
        print("  [PASS] Field hover tracks macro aliases and unsaved header types")
    finally:
        c.close()


def test_real_mmd():
    print("\n=== [2] Real MMD4Unity Project (MmdCommon.hlsl + MmdClassic.shader) ===")
    root = PROJECTS / "MMD4Unity"
    mmd_common = (root / "Assets/MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl").resolve()
    mmd_classic = (root / "Assets/MMD/Runtime/Rendering/Shaders/MmdClassic.shader").resolve()
    uri_hlsl = mmd_common.as_uri()
    uri_shader = mmd_classic.as_uri()
    hlsl_text = mmd_common.read_text(encoding="utf-8")
    shader_text = mmd_classic.read_text(encoding="utf-8")

    depth_start = hlsl_text.index("MmdDepthVertex(")
    comp_pos = pos_of(hlsl_text, hlsl_text[depth_start : depth_start + 600], 0)
    idx_comp = hlsl_text.index("input.positionOS.xyz", depth_start) + len("input.")
    comp_pos = {
        "line": hlsl_text.count("\n", 0, idx_comp),
        "character": len(hlsl_text[:idx_comp].rsplit("\n", 1)[-1]),
    }
    idx_uv_ref = hlsl_text.index("TRANSFORM_TEX(input.uv", depth_start) + len("TRANSFORM_TEX(input.")
    uv_ref_pos = {
        "line": hlsl_text.count("\n", 0, idx_uv_ref),
        "character": len(hlsl_text[:idx_uv_ref].rsplit("\n", 1)[-1]),
    }
    depth_attr_start = hlsl_text.index("struct MmdDepthAttributes")
    idx_uv_decl = hlsl_text.index("float2 uv", depth_attr_start)
    uv_decl_line = hlsl_text.count("\n", 0, idx_uv_decl)

    doc = {"uri": uri_hlsl}
    position = dict(comp_pos, character=comp_pos["character"] + 2)
    decl_line = hlsl_text.count("\n", 0, hlsl_text.index("float4 positionOS", depth_attr_start))

    def open_depth(client):
        client.send(method="textDocument/didOpen", params={"textDocument": {
            **doc, "languageId": "unity-hlsl", "version": 1, "text": hlsl_text,
        }})
        client.call("workspace/executeCommand", {"command": "winc.shader.setContext",
                    "arguments": [{**doc, "contextId": "MmdClassic.shader:DepthOnly"}]})

    # Each order needs a fresh snapshot. Repeating a token request in one
    # session would only test the proxy cache, hiding backend state changes.
    reference = None
    for first in ("immediate", "delayed", "hover", "definition"):
        client = init_client(root)
        try:
            open_depth(client)
            if first == "delayed":
                client.drain(1.5)
            elif first in ("hover", "definition"):
                result = client.call("textDocument/" + first, {"textDocument": doc, "position": position})
                if first == "hover":
                    assert "float4 positionOS" in str(result), result
                else:
                    assert result and result[0]["range"]["start"]["line"] == decl_line, result
            data = client.call("textDocument/semanticTokens/full", {"textDocument": doc})["data"]
            if reference is None:
                assert any(line == decl_line and ty == "field" and mods & 1
                           for line, _, _, ty, mods in decode_semantic_tokens(data))
                reference = data
            assert data == reference, f"semantic token drift after {first}"
        finally:
            client.close()
    print("  [PASS] Semantic tokens independent of delay, hover and F12")

    c = init_client(root)
    try:
        open_depth(c)
        ctxs = c.call("workspace/executeCommand", {"command": "winc.shader.listContexts", "arguments": [{"uri": uri_hlsl}]})
        assert len(ctxs["contexts"]) == 20, f"Expected 20 contexts, got {len(ctxs['contexts'])}"
        c.drain(0.6)

        # Clean file: OFF -> A -> OFF
        for on in (False, True, False):
            prev = c.diag_events.get(uri_hlsl, 0)
            c.call("workspace/executeCommand", {"command": "winc.shader.setVariant", "arguments": [{"uri": uri_hlsl, "keywords": {"_ALPHATEST_ON": on}}]})
            comp = completion_labels(c.call("textDocument/completion", {"textDocument": {"uri": uri_hlsl}, "position": comp_pos, "context": {"triggerKind": 2, "triggerCharacter": "."}}))
            expected = ["positionOS", "uv"] if on else ["positionOS"]
            assert comp == expected, f"MMD clean on={on}: comp={comp} != {expected}"

            defn = c.call("textDocument/definition", {"textDocument": {"uri": uri_hlsl}, "position": uv_ref_pos})
            hov = c.call("textDocument/hover", {"textDocument": {"uri": uri_hlsl}, "position": uv_ref_pos})
            if on:
                assert defn and defn[0]["range"]["start"]["line"] == uv_decl_line, f"MMD F12 failed: {defn}"
                hov_str = json.dumps(hov, ensure_ascii=False)
                assert "float2" in hov_str and "no variant" not in hov_str.lower() and "未选择变体" not in hov_str, f"MMD hover unexpected: {hov_str}"
            else:
                assert not defn, f"MMD OFF F12 should be empty: {defn}"
                assert hov is None, f"MMD OFF hover on inactive line should be None: {hov}"

            sem = c.call("textDocument/semanticTokens/full", {"textDocument": {"uri": uri_hlsl}})
            sem_toks = decode_semantic_tokens(sem["data"])
            uv_decl_toks = [t for t in sem_toks if t[0] == uv_decl_line]
            if on:
                assert all(t[3] != "comment" for t in uv_decl_toks), f"MMD ON uv decl has comment token: {uv_decl_toks}"
            else:
                assert uv_decl_toks == [], f"MMD OFF uv decl should have no tokens: {uv_decl_toks}"

            diags = c.wait_for_diag(uri_hlsl, prev)
            errs = [d for d in diags if d.get("severity") == 1]
            assert len(errs) == 0, f"MMD clean on={on} DXC errors: {errs}"
            print(f"  [PASS] MMD clean on={on}: comp={comp}, uv_decl_toks={[(t[3], t[4]) for t in uv_decl_toks]}, dxc_errs=0, inactive_regions={len(c.inactive.get(uri_hlsl, []))}")

        # Broken in-memory edit (no disk modification): inject output.s0Missing inside MmdDepthVertex #if _ALPHATEST_ON
        inject_at = hlsl_text.index("output.uv = TRANSFORM_TEX(input.uv, _BaseMap);", depth_start)
        broken = (
            hlsl_text[:inject_at]
            + "output.s0Missing = output.uv; "
            + hlsl_text[inject_at:]
        )
        prev = c.diag_events.get(uri_hlsl, 0)
        menu = c.doc_contexts[uri_hlsl]
        c.send(
            method="textDocument/didChange",
            params={"textDocument": {"uri": uri_hlsl, "version": 2}, "contentChanges": [{"text": broken}]},
        )
        d_off = c.wait_for_diag(uri_hlsl, prev)
        # Each notification replaces the decoded list, even for identical JSON.
        assert c.doc_contexts[uri_hlsl] is menu, "Body-only edit resent the picker"
        assert len([d for d in d_off if d.get("severity") == 1]) == 0, f"MMD broken OFF should have 0 errors: {d_off}"

        prev = c.diag_events.get(uri_hlsl, 0)
        c.call("workspace/executeCommand", {"command": "winc.shader.setVariant", "arguments": [{"uri": uri_hlsl, "keywords": {"_ALPHATEST_ON": True}}]})
        d_on = c.wait_for_diag(uri_hlsl, prev)
        errs_on = [d for d in d_on if d.get("severity") == 1]
        assert len(errs_on) == 1 and "s0Missing" in errs_on[0]["message"], f"MMD broken ON expected s0Missing error: {errs_on}"
        print(f"  [PASS] MMD broken DXC: OFF=0 errs, ON=1 err ({errs_on[0]['message']})")

        # ShaderLab #pragma vertex & #include jump on MmdClassic.shader
        c.send(
            method="textDocument/didOpen",
            params={"textDocument": {"uri": uri_shader, "languageId": "shaderlab", "version": 1, "text": shader_text}},
        )
        p_vert = pos_of(shader_text, "#pragma vertex MmdDepthVertex", len("#pragma vertex "))
        def_vert = c.call("textDocument/definition", {"textDocument": {"uri": uri_shader}, "position": p_vert})
        assert def_vert and def_vert[0]["uri"] == uri_hlsl, f"Pragma vertex jump failed: {def_vert}"
        p_inc = pos_of(shader_text, '#include "MmdCommon.hlsl"', len('#include "'))
        def_inc = c.call("textDocument/definition", {"textDocument": {"uri": uri_shader}, "position": p_inc})
        assert def_inc and def_inc[0]["uri"] == uri_hlsl, f"Include jump failed: {def_inc}"
        print(f"  [PASS] MmdClassic.shader F12: #pragma vertex MmdDepthVertex -> line {def_vert[0]['range']['start']['line']+1}, #include -> MmdCommon.hlsl")
    finally:
        c.close()


def test_real_lrp():
    print("\n=== [3] Real LaevatainRenderPipeline (DepthOnlyPass.hlsl + Lit.shader) ===")
    root = PROJECTS / "LaevatainRenderPipeline"
    depth_pass = (root / "Assets/Scripts/Rendering/Shader/Common/DepthOnlyPass.hlsl").resolve()
    lit_shader = (root / "Assets/Scripts/Rendering/Shader/Lit/Lit.shader").resolve()
    uri_hlsl = depth_pass.as_uri()
    uri_shader = lit_shader.as_uri()
    hlsl_text = depth_pass.read_text(encoding="utf-8")
    shader_text = lit_shader.read_text(encoding="utf-8")

    comp_pos = pos_of(hlsl_text, "output.positionCS = TransformObjectToHClip", len("output."))
    uv_ref_pos = pos_of(hlsl_text, "output.uv = TRANSFORM_TEX", len("output."))
    uv_decl_line = pos_of(hlsl_text, "float2 uv       : TEXCOORD0;")["line"]
    vd_ref_pos = pos_of(hlsl_text, "output.viewDirTS = GetViewDirectionTangentSpace", len("output."))
    vd_decl_line = pos_of(hlsl_text, "half3 viewDirTS     : TEXCOORD1;")["line"]

    c = init_client(root)
    try:
        c.send(
            method="textDocument/didOpen",
            params={"textDocument": {"uri": uri_hlsl, "languageId": "unity-hlsl", "version": 1, "text": hlsl_text}},
        )
        ctxs = c.call("workspace/executeCommand", {"command": "winc.shader.listContexts", "arguments": [{"uri": uri_hlsl}]})
        assert len(ctxs["contexts"]) == 1 and ctxs["contexts"][0]["label"] == "Lit.shader:DepthOnly", ctxs
        kws = set(ctxs["contexts"][0]["keywords"])
        assert "_ALPHATEST_ON" in kws and "_PARALLAXMAP" in kws and "LOD_FADE_CROSSFADE" in kws, kws
        c.drain(0.6)

        states = [
            ("OFF", False, False, ["positionCS"]),
            ("A", True, False, ["positionCS", "uv"]),
            ("A+P", True, True, ["positionCS", "uv", "viewDirTS"]),
            ("P", False, True, ["positionCS"]),
            ("OFF_back", False, False, ["positionCS"]),
        ]
        for label, a_on, p_on, expected in states:
            prev = c.diag_events.get(uri_hlsl, 0)
            c.call(
                "workspace/executeCommand",
                {
                    "command": "winc.shader.setVariant",
                    "arguments": [{"uri": uri_hlsl, "keywords": {"_ALPHATEST_ON": a_on, "_PARALLAXMAP": p_on}}],
                },
            )
            comp = completion_labels(
                c.call(
                    "textDocument/completion",
                    {"textDocument": {"uri": uri_hlsl}, "position": comp_pos, "context": {"triggerKind": 2, "triggerCharacter": "."}},
                )
            )
            assert comp == expected, f"LRP {label}: comp={comp} != {expected}"

            def_uv = c.call("textDocument/definition", {"textDocument": {"uri": uri_hlsl}, "position": uv_ref_pos})
            def_vd = c.call("textDocument/definition", {"textDocument": {"uri": uri_hlsl}, "position": vd_ref_pos})
            assert (bool(def_uv) and def_uv[0]["range"]["start"]["line"] == uv_decl_line) == a_on, f"LRP {label} uv def={def_uv}"
            assert (bool(def_vd) and def_vd[0]["range"]["start"]["line"] == vd_decl_line) == (a_on and p_on), f"LRP {label} vd def={def_vd}"

            sem = c.call("textDocument/semanticTokens/full", {"textDocument": {"uri": uri_hlsl}})
            sem_toks = decode_semantic_tokens(sem["data"])
            uv_toks = [t for t in sem_toks if t[0] == uv_decl_line]
            vd_toks = [t for t in sem_toks if t[0] == vd_decl_line]
            if a_on:
                assert all(t[3] != "comment" for t in uv_toks), f"LRP {label} uv decl comment bug: {uv_toks}"
            else:
                assert uv_toks == [], f"LRP {label} OFF uv decl leaked tokens: {uv_toks}"
            if a_on and p_on:
                assert all(t[3] != "comment" for t in vd_toks), f"LRP {label} vd decl comment bug: {vd_toks}"
            else:
                assert vd_toks == [], f"LRP {label} OFF vd decl leaked tokens: {vd_toks}"

            diags = c.wait_for_diag(uri_hlsl, prev)
            errs = [d for d in diags if d.get("severity") == 1]
            assert len(errs) == 0, f"LRP clean {label} DXC errors: {errs}"
            print(f"  [PASS] LRP clean {label:8s}: comp={comp}, uv_toks={[(t[3], t[4]) for t in uv_toks]}, vd_toks={[(t[3], t[4]) for t in vd_toks]}, dxc_errs=0")

        # Fault check with automatic LitInput.hlsl preamble (no local mirror dir needed!)
        broken = hlsl_text.replace(
            "output.uv = TRANSFORM_TEX(input.texcoord, _BaseMap);",
            "output.s0Missing = output.uv; output.uv = TRANSFORM_TEX(input.texcoord, _BaseMap);",
            1,
        )
        prev = c.diag_events.get(uri_hlsl, 0)
        menu = c.doc_contexts[uri_hlsl]
        c.send(
            method="textDocument/didChange",
            params={"textDocument": {"uri": uri_hlsl, "version": 2}, "contentChanges": [{"text": broken}]},
        )
        d_off = c.wait_for_diag(uri_hlsl, prev)
        # Each notification replaces the decoded list, even for identical JSON.
        assert c.doc_contexts[uri_hlsl] is menu, "Body-only edit resent the picker"
        assert len([d for d in d_off if d.get("severity") == 1]) == 0

        prev = c.diag_events.get(uri_hlsl, 0)
        c.call("workspace/executeCommand", {"command": "winc.shader.setVariant", "arguments": [{"uri": uri_hlsl, "keywords": {"_ALPHATEST_ON": True, "_PARALLAXMAP": False}}]})
        d_on = c.wait_for_diag(uri_hlsl, prev)
        errs_on = [d for d in d_on if d.get("severity") == 1]
        assert len(errs_on) == 1 and "s0Missing" in errs_on[0]["message"], f"LRP broken A expected s0Missing: {errs_on}"
        print(f"  [PASS] LRP broken DXC (auto LitInput preamble): OFF=0 errs, A=1 err ({errs_on[0]['message']})")

        # Lit.shader #pragma vertex DepthOnlyVertex F12 jump
        c.send(
            method="textDocument/didOpen",
            params={"textDocument": {"uri": uri_shader, "languageId": "shaderlab", "version": 1, "text": shader_text}},
        )
        p_vert = pos_of(shader_text, "#pragma vertex DepthOnlyVertex", len("#pragma vertex "))
        def_vert = c.call("textDocument/definition", {"textDocument": {"uri": uri_shader}, "position": p_vert})
        assert def_vert and def_vert[0]["uri"] == uri_hlsl, f"Lit.shader pragma vertex jump failed: {def_vert}"
        print(f"  [PASS] Lit.shader F12: #pragma vertex DepthOnlyVertex -> DepthOnlyPass.hlsl:{def_vert[0]['range']['start']['line']+1}")

        # Verify C2 winc/documentContext + toggleVariant round-trip
        c.drain(0.2)
        items = c.doc_contexts.get(uri_hlsl, [])
        assert len(items) == 2, f"Expected 2 C2 pills for DepthOnlyPass.hlsl, got {items}"
        ctx_pill, var_pill = items[0], items[1]
        assert ctx_pill["id"] == "context" and ctx_pill["kind"] == "select"
        assert var_pill["id"] == "variants" and var_pill["kind"] == "multiSelect"
        # Currently _ALPHATEST_ON is ON from previous broken check; toggle it OFF
        c.call("workspace/executeCommand", {"command": "winc.shader.toggleVariant", "arguments": [{"uri": uri_hlsl, "keyword": "_ALPHATEST_ON"}]})
        c.drain(0.1)
        var_after_off = next(i for i in c.doc_contexts[uri_hlsl] if i["id"] == "variants")
        assert var_after_off["label"].startswith("0 / "), f"Expected 0 active variants after toggle OFF: {var_after_off['label']}"
        # Toggle _ALPHATEST_ON back ON via generic command payload emitted in pill option
        alpha_opt = next(
            opt
            for sec in var_after_off["sections"]
            for opt in sec["items"]
            if opt["label"] == "_ALPHATEST_ON"
        )
        assert alpha_opt["state"] == "unchecked"
        c.call("workspace/executeCommand", alpha_opt["command"])
        c.drain(0.1)
        var_after_on = next(i for i in c.doc_contexts[uri_hlsl] if i["id"] == "variants")
        assert var_after_on["label"].startswith("1 / ") and var_after_on["badge"] == "active"
        print(f"  [PASS] C2 winc/documentContext + toggleVariant round-trip: {var_after_off['label']} -> {var_after_on['label']}")
    finally:
        c.close()


def test_standalone_signatures():
    # No ShaderLab consumer: hover may be empty and completion may have
    # only one declaration. Follow nested includes without looping.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        assets = root / "Assets"
        assets.mkdir()
        (root / "Packages").mkdir()
        (assets / "Common.hlsl").write_text('#include "Math.hlsl"\n')
        (assets / "Math.hlsl").write_text(
            '#include "Common.hlsl"\n'
            'float3 ToWorld(float3 xyz) { return xyz; }\n'
            'float3 ToWorld(float4 pos) { return pos.xyz; }\n')
        path = assets / "Test.hlsl"
        text = '#include "Common.hlsl"\nfloat3 test() { return ToWorld(); }'
        path.write_text(text)
        c = init_client(root)
        try:
            uri = path.as_uri()
            c.send(method="textDocument/didOpen", params={"textDocument": {
                "uri": uri, "languageId": "unity-hlsl", "version": 1, "text": text}})
            result = c.call("textDocument/signatureHelp", {
                "textDocument": {"uri": uri}, "position": pos_of(text, "ToWorld(", len("ToWorld("))})
            assert result and len(result["signatures"]) == 2, result
            def labels():
                res = c.call("textDocument/signatureHelp", {
                    "textDocument": {"uri": uri}, "position": pos_of(text, "ToWorld(", len("ToWorld(")),
                    "context": {"triggerKind": 3, "isRetrigger": True}})
                return [o["label"] for o in (res or {}).get("signatures", [])]

            header = assets / "Math.hlsl"
            hdoc = {"uri": header.as_uri()}
            c.send(method="textDocument/didOpen", params={"textDocument": {
                **hdoc, "version": 1, "languageId": "unity-hlsl", "text": header.read_text()}})
            assert len(labels()) == 2
            def change(version, source):
                c.send(method="textDocument/didChange", params={
                    "textDocument": {**hdoc, "version": version}, "contentChanges": [{"text": source}]})

            change(2, "float ToWorld(int unsaved) { return 1; }")
            assert labels() == ["float ToWorld(int unsaved)"]
            change(3, "// declaration removed")
            assert not labels() and not labels()
            change(4, "float ToWorld(float restored) { return 1; }")
            assert labels() == ["float ToWorld(float restored)"]
            change(3, "// late message")
            assert labels() == ["float ToWorld(float restored)"]
            shader = assets / "Entry.shader"
            shader_text = ('Shader "Test" { SubShader { Pass {\nHLSLPROGRAM\n'
                           '#pragma vertex OnlyInMemory\n#include "Math.hlsl"\nENDHLSL\n} } }')
            shader.write_text(shader_text)
            c.send(method="textDocument/didOpen", params={"textDocument": {
                "uri": shader.as_uri(), "version": 1, "languageId": "shaderlab", "text": shader_text}})
            change(5, "\nfloat4 OnlyInMemory(float4 v) { return v; }")
            query = {"textDocument": {"uri": shader.as_uri()},
                     "position": pos_of(shader_text, "OnlyInMemory")}
            location = c.call("textDocument/definition", query)
            assert location and location[0]["uri"] == hdoc["uri"] and location[0]["range"]["start"]["line"] == 1, location
            assert "OnlyInMemory" in completion_labels(c.call("textDocument/completion", query))
            c.send(method="textDocument/didClose", params={"textDocument": hdoc})
            assert len(labels()) == 2
            assert "OnlyInMemory" not in completion_labels(c.call("textDocument/completion", query))
            print("  [PASS] Nested includes, live edits, miss invalidation, F12, pragma completion and disk restore")
        finally:
            c.close()


def test_signature_help():
    root = PROJECTS / "MMD4Unity"
    uri = (root / "Assets/MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl").as_uri()
    c = init_client(root)
    try:
        # Edit only the in-memory overlay. Use the actual URP include graph.
        prefix = (
            '#include "Packages/com.unity.render-pipelines.universal/ShaderLibrary/Lighting.hlsl"\n'
            'half3 test(BRDFData brdf, InputData input) {\n    return '
        )
        def query(version, method, expr, suffix=");"):
            text = prefix + expr + suffix + "\n}\n"
            doc = {"uri": uri, "version": version}
            if version == 1:
                c.send(method="textDocument/didOpen", params={
                    "textDocument": dict(doc, languageId="unity-hlsl", text=text)})
            else:
                c.send(method="textDocument/didChange", params={
                    "textDocument": doc, "contentChanges": [{"text": text}]})
            return c.call("textDocument/" + method, {
                "textDocument": {"uri": uri}, "position": pos_of(text, prefix + expr, len(prefix + expr))})

        for version, suffix in enumerate([";", "();"], 1):
            items = query(version, "completion", "GlobalIll", suffix)["items"]
            fn = next(item for item in items if item["label"] == "GlobalIllumination")
            if version == 1:
                assert fn["insertText"] == "GlobalIllumination($0)" and fn["insertTextFormat"] == 2, fn
            else:
                assert "(" not in fn.get("insertText", ""), fn

        cases = [
            ("", 0, [5, 6, 7, 8, 9]),
            ("brdf, ", 1, [5, 6, 7, 8, 9]),
            ("brdf, input.bakedGI, ", 2, [5, 6]),
            ("brdf, brdf, ", 2, [7, 8, 9]),
            ("brdf, half3(1,2,3), 1, input.normalWS, input.normalWS, ", 5, [6]),
            ("brdf, unknown, ", 2, [5, 6, 7, 8, 9]),
        ]
        version = 2
        for args, active, expected in cases:
            if args == "brdf, input.bakedGI, ":
                version += 1
                members = query(version, "completion", "GlobalIllumination(brdf, input.")
                assert "bakedGI" in completion_labels(members)
            version += 1
            result = query(version, "signatureHelp", "GlobalIllumination(" + args)
            assert result and result["activeParameter"] == active, result
            sizes = sorted(len(sig["parameters"]) for sig in result["signatures"])
            assert sizes == expected, (args, sizes)
            for sig in result["signatures"]:
                start, end = sig["parameters"][active]["label"]
                assert sig["label"][start:end] == sig["label"].split("(")[1][:-1].split(", ")[active]
            print(f"  [PASS] GlobalIllumination({args}|) -> {sizes}")

        c.call("workspace/executeCommand", {"command": "winc.shader.setContext", "arguments": [
            {"uri": uri, "contextId": "MmdClassic.shader:DepthOnly"}]})
        prefix = (
            "#if defined(_ALPHATEST_ON)\nfloat Pick(float3 a) { return a.x; }\n"
            "#else\nfloat Pick(float2 b) { return b.y; }\n#endif\nfloat test(){ return "
        )
        for on, ty in [(False, "float2"), (True, "float3"), (False, "float2")]:
            c.call("workspace/executeCommand", {"command": "winc.shader.setVariant", "arguments": [
                {"uri": uri, "keywords": {"_ALPHATEST_ON": on}}]})
            version += 1
            result = query(version, "signatureHelp", "Pick(", "); }")
            labels = [s["label"] for s in result["signatures"]]
            assert len(labels) == 1 and ty in labels[0], labels
        prefix = prefix.replace("float2 b", "float4 b")
        result = query(version + 1, "signatureHelp", "Pick(", "); }")
        assert "float4 b" in result["signatures"][0]["label"], result
        print("  [PASS] Signature cache follows variant changes and declaration edits")
    finally:
        c.close()


if __name__ == "__main__":
    test_standalone_signatures()
    test_signature_help()
    test_dual_tab_isolation()
    test_hover_dependencies()
    test_real_mmd()
    test_real_lrp()
    print("\nALL S1 VERIFICATION CHECKS PASSED!")
