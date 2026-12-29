"""Endfield regression. Use real Unity DXC, edit only in-memory overlays."""
import re
from collections import Counter

from experiments.s2 import run as bench

ROOT = bench.s1.PROJECTS / "MMD4Unity"
FOLDER = ROOT / "Assets/MMDLocal/EndField/Shaders"
INCLUDE = re.compile(r'(?m)^\s*#include(?:_with_pragmas)?\s+"([^"]+)"')


def closure(path, text):
    pending = [(path, text)]
    seen = set()
    while pending:
        owner, body = pending.pop()
        for inc in INCLUDE.finditer(body):
            child = (owner.parent / inc[1]).resolve()
            if child.is_file() and child not in seen:
                seen.add(child)
                pending.append((child, child.read_text()))
    return seen


def expected_hosts(paths):
    hosts = {p: set() for p in paths if p.suffix == ".hlsl"}
    for shader in (p for p in paths if p.suffix == ".shader"):
        text = shader.read_text()
        shared = "\n".join(re.findall(r'HLSLINCLUDE(.*?)ENDHLSL', text, re.S))
        names = re.findall(r'(?m)^\s*Name\s+"([^"]+)"', text)
        blocks = re.findall(r'HLSLPROGRAM(.*?)ENDHLSL', text, re.S)
        assert len(names) == len(blocks)
        for name, block in zip(names, blocks):
            for path in closure(shader, shared + "\n" + block):
                if path in hosts:
                    hosts[path].add(shader.name + ":" + name)
    return hosts


def main():
    stats = Counter()
    s = bench.Session("s1", ROOT)
    c = s.c

    def run(action, error=None, token="WincBadType"):
        count = c.diag_events.get(uri, 0)
        action()
        ds = c.wait_for_diag(uri, count)
        if error is None:
            assert not ds, (path, ctx, ds[:3])
        else:
            assert any(d["severity"] == 1 and token in d["message"]
                       and d["range"]["start"] == error for d in ds), (path, ctx, ds[:3])
            stats["detected"] += 1

    def info():
        return s.command("listContexts", uri=uri)

    def jump(offset, dest, target):
        got = s.definition(path, bench.position(text, offset + 1))
        want = [bench.target(dest, dest.read_text(), target)]
        assert got == want, (path, ctx, got, want)
        stats["definitions"] += 1

    def probe(broken):
        run(lambda: s.open(path, broken), bench.position(broken, broken.index("WincBadType")))
        run(lambda: s.open(path, text))

    try:
        assert s.command("status")["dxcAvailable"]
        paths = [p for p in sorted(FOLDER.rglob("*")) if p.suffix.lower() in (".shader", ".hlsl")]
        assert paths and any(p.name == "SkinLitForwardPass.hlsl" for p in paths)
        hosts = expected_hosts(paths)
        for path in paths:
            uri = path.as_uri()
            text = path.read_text()
            ctx = None
            run(lambda: s.open(path, text))
            contexts = info()["contexts"]
            shader = path.suffix == ".shader"
            blocks = list(re.finditer(r'HLSLPROGRAM(.*?)ENDHLSL', text, re.S))
            if shader:
                assert [x["passName"] for x in contexts] == re.findall(r'(?m)^\s*Name\s+"([^"]+)"', text)
                assert len(blocks) == len(contexts)
            else:
                assert {c["label"] for c in contexts} == hosts[path] and contexts, (path, contexts, hosts[path])
            print(path.name, len(contexts), flush=True)
            for inc in INCLUDE.finditer(text):
                dest = (path.parent / inc[1]).resolve()
                if dest.is_file():
                    jump(inc.start(1), dest, 0)
                    stats["includes"] += 1
            for n, ctx in enumerate(contexts):
                run(lambda: s.command("setContext", uri=uri, contextId=ctx["id"]))
                state = info()
                assert state["activeContextId"] == ctx["id"]
                if shader:
                    block = blocks[n]
                    entries = list(re.finditer(r'#pragma\s+(vertex|fragment)\s+(\w+)', block[1]))
                    assert [m[2] for m in entries] == ctx["entryPoints"] and len(entries) == 2
                    for entry in entries:
                        name = entry[2]
                        pattern = re.compile(r'(?m)^\s*\w+\s+(' + name + r')\s*\(')
                        targets = [(dest, m.start(1)) for dest in closure(path, block[1]) | {path}
                                   for m in pattern.finditer(dest.read_text())]
                        if name == "LitPassFragment" and len(targets) == 2:
                            assert targets[0][0] == targets[1][0]
                            first = any("#define " + k in text for k in ("LIGHTING_MODEL_EYELASH", "ENDFIELD_TRANSLUCENT_CLOTH"))
                            targets = [targets[0 if first else 1]]
                        assert len(targets) == 1, (name, targets)
                        jump(block.start(1) + entry.start(2), *targets[0])
                        stats["entries"] += 1
                    # An exclusively fragment-stage error must survive vertex success.
                    at = block.end(1)
                    probe(text[:at] + "\n#if defined(SHADER_STAGE_FRAGMENT)\n/*中*/ WincBadType broken;\n#endif\n" + text[at:])
                else:
                    if path.stem.endswith("LitForwardPass"):
                        common = FOLDER / "ShaderLibrary/Lighting/EndfieldLightingCommon.hlsl"
                        functions = common.with_name("EndfieldLightingFunctions.hlsl")
                        for use, dest, decl in [
                            ("InputData", common, "struct InputData"),
                            ("SurfaceData", common, "struct SurfaceData"),
                            ("CustomPBRParams", common, "struct CustomPBRParams"),
                            ("UniversalFragmentPBR", functions, "float4 UniversalFragmentPBR"),
                        ]:
                            jump(text.index("::" + use) + 2 if use in ("InputData", "SurfaceData") else text.index(use),
                                 dest, dest.read_text().index(decl) + decl.index(use))
                        input_path = path.with_name(path.name.replace("ForwardPass", "Input"))
                        first = ctx["label"].startswith(("Endfield_Face.", "Endfield_Eyelash."))
                        use = "InitializeSurfaceData("
                        at = text.index(use) if first else text.rindex(use)
                        src = input_path.read_text()
                        target = src.index(use) if first else src.rindex(use)
                        jump(at, input_path, target)
                        stats["branches"] += 1
                    if path.stem == "EndfieldOutlinePass":
                        shader_path = FOLDER / "Character" / ctx["label"].split(":")[0]
                        dest = next(p for p in closure(shader_path, shader_path.read_text()) if p.name.endswith("LitInput.hlsl"))
                        src = dest.read_text()
                        first = ctx["label"].startswith(("Endfield_Face.", "Endfield_HairTranslucent."))
                        at = src.index("_OutlineWidth;") if first else src.rindex("_OutlineWidth;")
                        jump(text.index("_OutlineWidth"), dest, at)
                    stats["headers"] += 1
                local = sorted(set(ctx["keywords"]) & {"_ALPHATEST_ON", "_USE_TOON_RAMP", "_STROKE_ON", "_SHADOW_LUT_TEX"})
                if local:
                    for flags in [local, []]:
                        run(lambda: s.set(path, flags, []))
                        assert {k["name"] for k in info()["keywords"] if k["enabled"] and k["name"] in local} == set(flags)
                        stats["variants"] += 1
            if shader:
                entry = contexts[-1]["entryPoints"][-1]
                at = text.rindex("#pragma fragment " + entry) + len("#pragma fragment ")
                broken = text[:at] + "WincMissing" + text[at+len(entry):]
                run(lambda: s.open(path, broken), bench.position(broken, at), "WincMissing")
                run(lambda: s.open(path, text))
            else:
                probe("WincBadType broken;\n" + text)
            c.send(method="textDocument/didClose", params={"textDocument": {"uri": uri}})
        print(dict(stats))
    finally:
        s.close()


if __name__ == "__main__":
    main()
