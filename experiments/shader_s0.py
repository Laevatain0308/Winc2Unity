"""S0 read-only LSP replay. Source variants exist only in didOpen buffers."""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / ".local/s0"
PROJECTS = Path(os.getenv("UNITY_PROJECTS", Path.home() / "Documents/Unity/Project"))
ALPHA, PARALLAX = "_ALPHATEST_ON", "_PARALLAXMAP"
CASES = {
    "MMD4Unity": (
        "Assets/MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl",
        "MmdDepthAttributes",
        "MmdDepthVertex",
        "input.positionOS.xyz",
        "positionOS",
    ),
    "LaevatainRenderPipeline": (
        "Assets/Scripts/Rendering/Shader/Common/DepthOnlyPass.hlsl",
        "Varyings",
        "DepthOnlyVertex",
        "output.positionCS",
        "positionCS",
    ),
}


class Client:
    def __init__(self, engine, root, uri):
        self.uri = uri
        self.seq = 0
        self.inbox = queue.Queue()
        self.diags = []
        self.events = []
        self.sense = engine.startswith("sense")
        packages = {
            "Packages/" + p.name.split("@")[0]: str(p)
            for p in (root / "Library/PackageCache").glob(
                "com.unity.render-pipelines.*@*"
            )
        }
        self.includes = [str(root)]
        if os.getenv("S0_MIRROR"):
            mirror = BASE / "mirror" / root.name
            (mirror / "Packages").mkdir(exist_ok=True, parents=True)
            for name, target in packages.items():
                link = mirror / name
                if not link.is_symlink():
                    link.symlink_to(target, target_is_directory=True)
                assert link.resolve() == Path(target).resolve()
            self.includes.insert(0, str(mirror))
        self.config = {"includes": self.includes, "pathRemapping": packages}
        if os.getenv("S0_2018"):
            self.config["hlsl"] = {"version": "V2018"}
        cmd = (
            [
                BASE / engine / "target/release/shader-language-server",
                "--stdio",
                "--hlsl",
                "--config",
                json.dumps(self.config),
            ]
            if self.sense
            else [
                "dotnet",
                BASE
                / "own/src/ShaderLab.LanguageServer/bin/Release/net10.0/ShaderLab.LanguageServer.dll",
            ]
        )
        env = os.environ.copy()
        if self.sense and "S0_DXC" in env:
            env["DYLD_LIBRARY_PATH"] = env["S0_DXC"]
        self.p = subprocess.Popen(
            cmd, env=env, cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        threading.Thread(target=self.reader, daemon=True).start()

    def reader(self):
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
                        size = int(line.split(b":")[1])
                self.inbox.put(json.loads(self.p.stdout.read(size)))
        finally:
            self.inbox.put(None)

    def send(self, **msg):
        data = json.dumps(dict(jsonrpc="2.0", **msg)).encode()
        self.p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
        self.p.stdin.flush()

    def pump(self, timeout):
        msg = self.inbox.get(timeout=timeout)
        if msg is None:
            raise RuntimeError("server terminated")
        if "method" not in msg:
            return msg
        method, params = msg["method"], msg.get("params", {})
        if "id" in msg:
            result = [self.config] if method == "workspace/configuration" else None
            self.send(id=msg["id"], result=result)
        if method == "textDocument/publishDiagnostics" and params["uri"] == self.uri:
            self.diags = params["diagnostics"]
            self.events.append(len(self.diags))
        if method in ("window/showMessage", "window/logMessage"):
            print(str(params)[:200], file=sys.stderr)
        return {}

    def call(self, method, **params):
        self.seq += 1
        self.send(
            id=self.seq, method=method, params=None if method == "shutdown" else params
        )
        deadline = time.monotonic() + 25
        while True:
            msg = self.pump(max(0, deadline - time.monotonic()))
            if msg.get("id") == self.seq:
                if "error" in msg:
                    raise RuntimeError((method, msg["error"]))
                return msg.get("result")

    def settle(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                self.pump(max(0, end - time.monotonic()))
            except queue.Empty:
                break


def position(text, offset):
    return {
        "line": text.count("\n", 0, offset),
        "character": len(text[:offset].split("\n")[-1]),
    }


def replay(engine, project, mode):
    path, typename, entry, anchor, fixed = CASES[project]
    root = PROJECTS / project
    file = root / path
    text = file.read_text()
    mmd = project == "MMD4Unity"
    if mode == "broken":
        before = "output.uv = TRANSFORM_TEX(" + (
            "input.uv" if mmd else "input.texcoord"
        )
        assert before in text[text.index(entry + "(") :]
        index = text.index(before, text.index(entry + "("))
        text = text[:index] + "output.s0Missing = output.uv; " + text[index:]
    if mode in ("pass", "broken") and not mmd:
        text = '#include "Assets/Scripts/Rendering/Shader/Lit/LitInput.hlsl"\n' + text
    if mode in ("slice", "fault"):
        struct = re.search(
            r"struct " + typename + r"\s*\{.*?\};", text, re.DOTALL
        ).group()
        struct = re.sub(r" *UNITY_VERTEX_\w+", "", struct)
        prefix = (
            ""
            if mmd
            else text[
                text.index("#if defined(_PARALLAXMAP)") : text.index(
                    "struct Attributes"
                )
            ]
        )
        text = (
            prefix + struct + "\nfloat4 Probe(" + typename + " input) : SV_Target {\n"
        )
        if mode == "fault":
            text += "#if defined(_ALPHATEST_ON)\n    return input.s0Missing;\n#endif\n"
        text += "    return input." + fixed + ";\n}\n"
        anchor, entry = "input." + fixed, "Probe"
    offset = text.index(anchor, text.index(entry + "(")) + anchor.index(".") + 1
    lookup = (
        text.index("input.uv" if mmd else "output.uv", text.index(entry + "("))
        + (6 if mmd else 7)
        if mode in ("full", "d3d", "pass", "broken")
        else None
    )
    if mode in ("slice", "fault"):
        probe = "    float2 observed = input.uv;\n"
        if mode == "fault":
            probe = "#if defined(_ALPHATEST_ON)\n" + probe + "#endif\n"
        text = text.replace(
            "    return input." + fixed, probe + "    return input." + fixed
        )
        lookup = text.index("input.uv") + 6
        offset = text.index(anchor) + 6
    doc = {"uri": file.as_uri()}
    start = time.perf_counter()
    cli = Client(engine, root, doc["uri"])
    try:
        cap = cli.call(
            "initialize",
            processId=os.getpid(),
            rootUri=root.as_uri(),
            workspaceFolders=[{"uri": root.as_uri(), "name": project}],
            capabilities={
                "workspace": {"configuration": True},
                "textDocument": {
                    "diagnostic": {},
                    "completion": {"completionItem": {"snippetSupport": True}},
                },
            },
            initializationOptions={
                "includes": {"projectRoot": str(root)},
                **(
                    {"unity": {"analysisProfile": "d3d11"}}
                    if mode in ("d3d", "pass", "broken")
                    else {}
                ),
            }
            if not cli.sense
            else {},
        )["capabilities"]
        cli.send(method="initialized", params={})
        cli.send(
            method="textDocument/didOpen",
            params={
                "textDocument": dict(**doc, languageId="hlsl", version=1, text=text)
            },
        )
        cli.call("textDocument/documentSymbol", textDocument=doc)
        cold = round((time.perf_counter() - start) * 1000, 2)
        cli.settle(0.35)
        states = (
            [[], [ALPHA], []]
            if mmd
            else [[], [ALPHA], [ALPHA, PARALLAX], [PARALLAX], []]
        )
        for flags in states:
            cli.events.clear()
            t = time.perf_counter()
            if cli.sense:
                variant = dict(
                    **doc,
                    shadingLanguage="Hlsl",
                    entryPoint=entry,
                    stage="vertex"
                    if mode in ("full", "d3d", "pass", "broken")
                    else "fragment",
                    defines={k: "1" for k in flags},
                    includes=cli.includes,
                )
                if mode in ("d3d", "pass", "broken"):
                    variant["defines"].update(
                        SHADER_API_D3D11="1",
                        SHADER_API_DESKTOP="1",
                        SHADER_STAGE_VERTEX="1",
                        SHADER_TARGET="30" if mmd else "20",
                    )
                cli.send(
                    method="textDocument/didChangeShaderVariant",
                    params={"shaderVariant": variant},
                )
            else:
                variant = {
                    "mode": "editor",
                    "definedMacros": {k: 1 for k in flags},
                    "undefinedMacros": [k for k in (ALPHA, PARALLAX) if k not in flags],
                }
                if mode in ("d3d", "pass", "broken"):
                    variant.update(platform="desktop")
                    variant["definedMacros"].update(
                        SHADER_STAGE_VERTEX=1, SHADER_TARGET=30 if mmd else 20
                    )
                cli.call(
                    "workspace/executeCommand",
                    command="shaderlab.setAnalysisVariant",
                    arguments=[variant],
                )

            def complete():
                r = (
                    cli.call(
                        "textDocument/completion",
                        textDocument=doc,
                        position=position(text, offset),
                        context={"triggerKind": 2, "triggerCharacter": "."},
                    )
                    or []
                )
                return sorted(
                    {i["label"] for i in (r["items"] if isinstance(r, dict) else r)}
                )

            labels = complete()
            ms = round((time.perf_counter() - t) * 1000, 2)
            cli.settle(0.45)
            warm = []
            for _ in range(5):
                before = time.perf_counter()
                later = complete()
                warm.append(round((time.perf_counter() - before) * 1000, 2))
            target = {"textDocument": doc, "position": position(text, lookup)}
            definition = cli.call("textDocument/definition", **target)
            hover = cli.call("textDocument/hover", **target)
            tokens = (
                cli.call("textDocument/semanticTokens/full", textDocument=doc) or {}
            )
            data = tokens.get("data", [])
            line = col = 0
            uv = []
            for dl, dc, length, kind, mods in zip(*[iter(data)] * 5):
                line += dl
                col = dc if dl else col + dc
                if text.splitlines()[line][col : col + length] == "uv":
                    uv.append(
                        [
                            line + 1,
                            cap["semanticTokensProvider"]["legend"]["tokenTypes"][kind],
                        ]
                    )
            if cap.get("diagnosticProvider"):
                cli.diags = cli.call("textDocument/diagnostic", textDocument=doc)[
                    "items"
                ]
            cli.settle(0.15)
            errors = [
                [d["range"]["start"]["line"] + 1, d["message"][:140]]
                for d in cli.diags
                if d.get("severity", 1) == 1
            ]
            print(
                json.dumps(
                    {
                        "engine": engine,
                        "hlsl2018": bool(os.getenv("S0_2018")),
                        "dxc": "S0_DXC" in os.environ,
                        "mirror": bool(os.getenv("S0_MIRROR")),
                        "project": project,
                        "mode": mode,
                        "flags": flags,
                        "cold": cold,
                        "ms": ms,
                        "warm": warm,
                        "first": labels[:25],
                        "settled": later[:25],
                        "count": len(later),
                        "definition": str(definition).replace(str(root), "<root>")[
                            :480
                        ],
                        "hover": str(hover).replace(str(root), "<root>")[:150],
                        "tokens": len(data) // 5,
                        "uv": uv,
                        "pushes": list(cli.events),
                        "diagnostics": len(cli.diags),
                        "errors": len(errors),
                        "examples": errors[:4],
                        "messages": [d["message"][:120] for d in cli.diags[:3]],
                    }
                ),
                flush=True,
            )
        cli.call("shutdown")
        cli.send(method="exit", params=None)
        cli.p.stdin.close()
        try:
            cli.p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            print("shutdown timeout", engine, project, mode, file=sys.stderr)
    finally:
        if cli.p.poll() is None:
            cli.p.kill()
            cli.p.wait()


if __name__ == "__main__":
    for name in CASES:
        for mode in sys.argv[2:] or ("slice", "fault", "full"):
            replay(sys.argv[1], name, mode)
