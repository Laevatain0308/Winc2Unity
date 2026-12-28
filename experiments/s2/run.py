"""S2 paired probes. No writes to Unity projects. Run from Winc2Unity."""

import argparse
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import verify_shader_s1 as s1

DLL = Path(__file__).parent.resolve() / "bin/Release/net10.0/S2.dll"
OWN = ROOT / ".tools/ownself/ShaderLab.LanguageServer"
os.environ["WINC_SHADER_OWNSELF"] = os.environ.get("S2_WORKER", str(OWN) + ".dll")
A, P = "_ALPHATEST_ON", "_PARALLAXMAP"
ENGINES = ["s1", "native", "guard", "compose"]
LSP = ENGINES[:2]


def position(text, i):
    before = text[:i]
    return {"line": before.count("\n"), "character": utf16(before.rsplit("\n", 1)[-1])}


def utf16(text):
    return len(text.encode("utf-16-le")) // 2


def target(file, text, i):
    pos = position(text, i)
    return [file.name, pos["line"], pos["character"]]


def hits(res):
    if isinstance(res, dict):
        res = [res]
    out = []
    for r in res or []:
        if "range" in r:
            p = r["range"]["start"]
            line, col = p["line"], p["character"]
        else:
            line, col = r["line"], r["col"]
        out.append([Path(urlparse(r["uri"] or "").path).name, line, col])
    return out


def rss(pid):
    if not args.rss:
        return None
    rows = [
        list(map(int, l.split()))
        for l in subprocess.check_output(
            ["ps", "-axo", "pid=,ppid=,rss="], text=True
        ).splitlines()
    ]

    def tree(parent):
        return [r for p, pp, r in rows if p == parent] + [
            v for p, pp, r in rows if pp == parent for v in tree(p)
        ]

    return tree(pid)


def variant(flags, keys):
    return {
        "mode": "editor",
        "platform": "desktop",
        "definedMacros": dict(SHADER_STAGE_VERTEX=1, **{k: 1 for k in flags}),
        "undefinedMacros": sorted(set(keys) - set(flags)),
    }


class Session:
    def __init__(self, engine, root):
        self.e = engine
        self.direct = engine not in LSP
        self.versions = {}
        if self.direct:
            self.p = subprocess.Popen(
                ["dotnet", DLL, root], stdin=-1, stdout=-1, text=True
            )
        elif engine == "s1":
            self.c = s1.init_client(root)
            self.p = self.c.p
        else:
            old = s1.BIN
            try:
                s1.BIN = OWN
                self.c = s1.LspClient(root)
            finally:
                s1.BIN = old
            self.p = self.c.p
            self.c.call(
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootUri": root.as_uri(),
                    "capabilities": {},
                    "initializationOptions": {
                        "includes": {"projectRoot": str(root)},
                        "diagnostics": False,
                        "unity": {"analysisProfile": "d3d11"},
                    },
                },
            )
            self.c.send(method="initialized", params={})

    def close(self):
        if self.direct:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        else:
            self.c.close()

    def raw(self, **params):
        print(json.dumps(params), file=self.p.stdin, flush=True)
        return json.loads(self.p.stdout.readline())

    def open(self, file, text):
        uri = file.as_uri()
        if self.direct:
            return self.raw(uri=uri, text=text)
        ver = self.versions.get(uri, 0) + 1
        self.versions[uri] = ver
        td = {"uri": uri, "version": ver}
        if ver == 1:
            lang = (
                "shaderlab"
                if file.suffix == ".shader"
                else ("unity-hlsl" if self.e == "s1" else "hlsl")
            )
            self.c.send(
                method="textDocument/didOpen",
                params={"textDocument": dict(td, text=text, languageId=lang)},
            )
        else:
            self.c.send(
                method="textDocument/didChange",
                params={"textDocument": td, "contentChanges": [{"text": text}]},
            )

    def command(self, cmd, **params):
        return self.c.call(
            "workspace/executeCommand",
            {"command": "winc.shader." + cmd, "arguments": [params]},
        )

    def set(self, file, flags, keys):
        if self.e == "s1":
            return self.command(
                "setVariant", uri=file.as_uri(), clear=True, enable=flags
            )
        if self.e == "native":
            self.c.call(
                "workspace/executeCommand",
                {
                    "command": "shaderlab.setAnalysisVariant",
                    "arguments": [variant(flags, keys)],
                },
            )

    def definition(self, file, pos):
        return hits(
            self.c.call(
                "textDocument/definition",
                {"textDocument": {"uri": file.as_uri()}, "position": pos},
            )
        )

    def completion(self, file, pos):
        return s1.completion_labels(
            self.c.call(
                "textDocument/completion",
                {
                    "textDocument": {"uri": file.as_uri()},
                    "position": pos,
                    "context": {"triggerKind": 2, "triggerCharacter": "."},
                },
            )
        )

    def build(self, program, flags, keys):
        return dict(
            program=program,
            variant=variant(flags, keys),
            **({"guarded": True} if self.e == "guard" else {}),
        )


def clean(obj, root):
    return json.loads(
        json.dumps(obj)
        .replace(root.as_uri(), "file:///ROOT")
        .replace(str(root), "ROOT")
    )


def samples(root):
    a = root / "Assets"
    a.mkdir()
    (root / "Packages").mkdir()
    f = a / "Test.shader"
    for n in "AB":
        (a / (n + ".hlsl")).write_text(
            "float4 Vert(float4 v:POSITION):SV_POSITION {return v;}\n"
        )
    t = 'Shader "S2" {\nSubShader {\nHLSLINCLUDE\n#define SHARED 1\nENDHLSL\n'
    for n in "AB":
        t += 'Pass {\nName "' + n + '"\nHLSLPROGRAM\n#pragma vertex Vert\n'
        if n == "A":
            t += "#define LOCAL_FLAG 1\n"
        t += (
            '#include "'
            + n
            + '.hlsl"\n#if defined(LOCAL_FLAG)\nfloat localValue;\n#else\nfloat isolated;\n#endif\n'
        )
        t += "#if SHARED\nfloat inherited;\n#endif\nENDHLSL\n}\n"
    t += "}\n}\n"
    f.write_text(t)
    return f, t


def contexts(root, e, f, t):
    s = Session(e, root)
    result = {}
    try:
        uri = f.as_uri()
        s.open(f, t)
        if e == "s1":
            ctx = s.command("listContexts", uri=uri)
            s.command("setContext", uri=uri, contextId=ctx["contexts"][1]["id"])
        for prefix in ("", "\n"):
            src = prefix + t
            if prefix:
                s.open(f, src)
                if e == "s1":
                    ctx = s.command("listContexts", uri=uri)
                    result["afterEdit"] = [
                        ctx["selectedContextId"],
                        ctx["activeContextId"],
                    ]
            for name, idx in [
                ("A", src.index("vertex Vert")),
                ("B", src.rindex("vertex Vert")),
            ]:
                key = name + ("Moved" if prefix else "")
                if s.direct:
                    r = s.raw(
                        uri=uri,
                        **s.build(utf16(src[:idx]), [], []),
                        entry="Vert",
                        inspect=True,
                    )["result"]
                    got = hits(r.get("hits"))
                    result[key + "Info"] = r
                else:
                    got = s.definition(f, position(src, idx + 7))
                result[key] = got
                if e == "s1" and not prefix:
                    inactive = ctx["inactiveRegions"]
                    result[name + "Live"] = [
                        k
                        for k in ("localValue", "isolated", "inherited")
                        if not any(
                            x["start"]["line"]
                            <= src.count("\n", 0, src.index(k, idx))
                            <= x["end"]["line"]
                            for x in inactive
                        )
                    ]
        for label, block in [
            (
                "conflict",
                "#pragma multi_compile _ RED BLUE\n#ifdef RED\nfloat red;\n#endif\n#ifdef BLUE\nfloat blue;\n#endif",
            ),
            ("clean", "#ifndef X\nfloat live;\n#endif"),
            ("comment", "#ifndef X // comment\nfloat live;\n#endif"),
        ]:
            src = (
                'Shader "Probe" {\nSubShader {\nPass {\nHLSLPROGRAM\n#pragma vertex Vert\n'
                + block
                + "\nENDHLSL\n}\n}\n}"
            )
            s.open(f, src)
            flags = ["RED", "BLUE"] if label == "conflict" else []
            if s.direct:
                result[label] = s.raw(
                    uri=uri, inspect=True, **s.build(src.index("vertex"), flags, flags)
                )["result"]
            elif e == "s1":
                st = s.set(f, flags, flags)
                result[label] = {
                    "keywords": st["keywords"],
                    "inactive": st["inactiveRegions"],
                }
        return clean(result, root)
    finally:
        s.close()


def real(name, e):
    mmd = name == "MMD"
    if mmd:
        root = s1.PROJECTS / "MMD4Unity"
        folder = root / "Assets/MMD/Runtime/Rendering/Shaders"
        shader = folder / "MmdClassic.shader"
        header = folder / "MmdCommon.hlsl"
        entry, struct, fixed = "MmdDepthVertex", "MmdDepthAttributes", "positionOS"
        states = [[], [A], []]
    else:
        root = s1.PROJECTS / "LaevatainRenderPipeline"
        folder = root / "Assets/Scripts/Rendering/Shader"
        shader = folder / "Lit/Lit.shader"
        header = folder / "Common/DepthOnlyPass.hlsl"
        entry, struct, fixed = "DepthOnlyVertex", "Varyings", "positionCS"
        states = [[], [A], [A, P], [P], []]
    src = shader.read_text()
    txt = header.read_text()
    idx = src.index("#pragma vertex " + entry) + len("#pragma vertex ")
    program = utf16(src[:idx])
    entry_target = target(header, txt, txt.index(entry + "("))
    use = txt.index(entry + "(")
    decl = txt.index("struct " + struct)
    ref = {
        "uv": txt.index(
            "TRANSFORM_TEX(input.uv" if mmd else "output.uv = TRANSFORM_TEX", use
        )
        + len("TRANSFORM_TEX(input." if mmd else "output."),
        "fixed": txt.index(
            "input.positionOS.xyz"
            if mmd
            else "output.positionCS = TransformObjectToHClip",
            use,
        )
        + len("input." if mmd else "output."),
    }
    if not mmd:
        ref["viewDirTS"] = (
            txt.index("output.viewDirTS = GetViewDirectionTangentSpace", use) + 7
        )
    targets = {
        k: target(header, txt, txt.index(fixed if k == "fixed" else k, decl))
        for k in ref
    }
    offsets = {k: utf16(txt[:i]) for k, i in ref.items()}
    positions = {k: position(txt, i) for k, i in ref.items()}
    info = {
        "project": name,
        "engine": e,
        "targets": targets,
        "entry_target": entry_target,
        "hashes": [
            hashlib.sha256(p.read_bytes()).hexdigest() for p in (shader, header)
        ],
    }
    start = time.perf_counter()
    s = Session(e, root)
    try:
        info["host"] = s.open(shader, src)
        s.open(header, txt)
        uri = header.as_uri()
        if e == "s1":
            ctx = s.command("listContexts", uri=uri)
            info["contextCount"] = len(ctx["contexts"])
            chosen = next(
                x for x in ctx["contexts"] if x["label"] == shader.name + ":DepthOnly"
            )
            info["context"] = chosen
            s.command("setContext", uri=uri, contextId=chosen["id"])
        keys = [A] if mmd else [A, P]

        def build(flags):
            return s.build(program, flags, keys)

        if s.direct:
            info["entry"] = s.raw(uri=shader.as_uri(), entry=entry, **build([]))
            info["entry_hits"] = hits(info["entry"]["result"].get("hits"))
        else:
            info["entry_hits"] = s.definition(shader, position(src, idx))
        info["startToEntryMs"] = (time.perf_counter() - start) * 1000
        info["rssKiB"] = [rss(s.p.pid)]
        results = []
        for flags in states:
            data = {"flags": flags}
            if s.direct:
                data["build"] = s.raw(
                    uri=uri,
                    offset=offsets["fixed"],
                    complete=offsets["fixed"],
                    structure=struct,
                    **build(flags),
                )
                r = data["build"]["result"]
                data["fields"] = r.get("fields")
                data["valid"] = (
                    "hits" in r and r.get("status", "Accepted") == "Accepted"
                )
            else:
                s.set(header, flags, keys)
                data["fields"] = s.completion(header, positions["fixed"])
                data["valid"] = True
            expected = (
                [fixed]
                + (["uv"] if A in flags else [])
                + (["viewDirTS"] if P in flags and A in flags else [])
            )
            data["fields_ok"] = data["valid"] and sorted(
                data["fields"] or []
            ) == sorted(expected)
            data["jump"] = {}
            for k, pos in positions.items():
                expected_hit = [targets[k]] if k == "fixed" or k in expected else []
                if s.direct:
                    r = s.raw(uri=uri, offset=offsets[k])["result"]
                    got = hits(r.get("hits"))
                else:
                    r = {}
                    got = s.definition(header, pos)
                data["jump"][k] = {
                    "got": got,
                    "expected": expected_hit,
                    "ok": data["valid"] and got == expected_hit,
                    "query": r.get("query"),
                }
            results.append(data)
        info["states"] = results
        info["rssKiB"].append(rss(s.p.pid))
        # Do not benchmark a rejected composition as a fast result.
        if not all(d["jump"]["fixed"]["ok"] for d in results):
            return clean(info, root)

        def bench(kind, n):
            samples = []
            for i in range(n + args.warm):
                flags = [A] if i % 2 == 0 else []
                if kind == "edit":
                    changed = txt + "\n// s2 " + str(i)
                before = time.perf_counter_ns()
                if kind == "edit":
                    s.open(header, changed)
                if s.direct:
                    opts = (
                        build(flags if kind == "switch" else [])
                        if kind != "hot"
                        else {}
                    )
                    row = s.raw(uri=uri, offset=offsets["fixed"], **opts)
                    got = hits(row.pop("result").get("hits"))
                else:
                    if kind == "switch":
                        s.set(header, flags, keys)
                    got = s.definition(header, positions["fixed"])
                    row = {}
                row["wall"] = (time.perf_counter_ns() - before) / 1e6
                row["ok"] = got == [targets["fixed"]]
                if kind == "switch":
                    active = (
                        hits(s.raw(uri=uri, offset=offsets["uv"])["result"].get("hits"))
                        if s.direct
                        else s.definition(header, positions["uv"])
                    )
                    row["variant_ok"] = active == ([targets["uv"]] if flags else [])
                if i >= args.warm:
                    samples.append(row)
            info[kind] = samples
            info["rssKiB"].append(rss(s.p.pid))

        for kind in ("hot", "switch", "edit"):
            bench(kind, args.n)
        # Last switch is OFF with even sample counts.
        if not s.direct:
            s.c.drain(0.6)
        else:
            time.sleep(0.6)
        info["rssKiB"].append(rss(s.p.pid))
        # Real typing, missing member instead of an existing identifier.
        for prefix in ("", "u"):
            replaced = txt[: ref["fixed"]] + prefix + txt[ref["fixed"] + len(fixed) :]
            s.open(header, replaced)
            if s.direct:
                probe = s.raw(
                    uri=uri,
                    complete=offsets["fixed"] + len(prefix),
                    prefix=prefix,
                    **build([A]),
                )["result"]
                fields = probe.get("fields")
            else:
                s.set(header, [A], keys)
                fields = s.completion(
                    header, position(replaced, ref["fixed"] + len(prefix))
                )
                probe = {}
            info["typing_" + prefix] = {
                "fields": fields,
                "completion": probe.get("completion"),
                "status": probe.get("status"),
                "uv": "uv" in (fields or []),
            }
        return clean(info, root)
    finally:
        s.close()


def summarize(info):
    print(
        info["project"],
        info["engine"],
        "entry",
        info["entry_hits"] == [info["entry_target"]],
        "fields",
        [d["fields_ok"] for d in info["states"]],
        "jump",
        [
            "".join("Y" if v["ok"] else "-" for v in d["jump"].values())
            for d in info["states"]
        ],
        "rss",
        [round(sum(x) / 1024, 1) for x in info["rssKiB"] if x],
    )
    for kind in ("hot", "switch", "edit"):
        if kind not in info:
            continue
        data = info[kind]
        wall = sorted(d["wall"] for d in data)
        print(
            " ",
            kind,
            sum(d["ok"] for d in data),
            round(statistics.median(wall), 3),
            round(wall[math.ceil(0.95 * len(wall)) - 1], 3),
            "alloc MiB",
            round(statistics.median(d.get("bytes", 0) for d in data) / 2**20, 3),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rss", action="store_true")
    parser.add_argument("--n", type=int, default=30)
    parser.add_argument("--warm", type=int, default=6)
    parser.add_argument("--engines", nargs="+", choices=ENGINES, default=ENGINES)
    parser.add_argument("--out", type=Path, default=ROOT / "results/shader-s2")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    def save(name, data):
        (args.out / (name + ".json")).write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        )

    with tempfile.TemporaryDirectory() as tmp:
        r = Path(tmp).resolve()
        f, t = samples(r)
        save("contexts", {e: contexts(r, e, f, t) for e in args.engines})
    for name in ("MMD", "LRP"):
        for e in args.engines:
            info = real(name, e)
            save(name + "-" + e, info)
            summarize(info)
