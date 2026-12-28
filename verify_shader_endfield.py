"""Endfield regression. Use real Unity DXC, edit only in-memory overlays."""
import re
from collections import Counter

from experiments.s2 import run as bench

ROOT = bench.s1.PROJECTS / "MMD4Unity"
FOLDER = ROOT / "Assets/MMDLocal/EndField/Shaders"
PROBES = {
    "EndfieldHairCommon": ("_AngelRingLUT", 3),
    "EndfieldOutlinePass": ("_OutlineWidth", 5),
    "EndfieldShadowDepthPass": ("_BaseMap_ST", 18),
    "EndfieldCommon": ("Endfield_AdjustSaturation", 16),
}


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
        assert len(paths) == 13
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
                symbol, count = PROBES[path.stem]
                assert len(contexts) == count
            print(path.name, len(contexts), flush=True)
            for inc in re.finditer(r'(?m)^\s*#include\s+"([^"]+)"', text):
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
                        dest = path
                        if name.startswith("Endfield"):
                            dest = FOLDER / "Includes" / ("EndfieldOutlinePass.hlsl" if "Outline" in name else "EndfieldShadowDepthPass.hlsl")
                        match = re.search(r'(?m)^\s*\w+\s+(' + name + r')\s*\(', dest.read_text())
                        assert match, name
                        jump(block.start(1) + entry.start(2), dest, match.start(1))
                        stats["entries"] += 1
                    # An exclusively fragment-stage error must survive vertex success.
                    at = block.end(1)
                    probe(text[:at] + "\n#if defined(SHADER_STAGE_FRAGMENT)\n/*中*/ WincBadType broken;\n#endif\n" + text[at:])
                else:
                    dest = path if path.stem == "EndfieldCommon" else FOLDER / "Character" / ctx["label"].split(":")[0]
                    jump(text.rindex(symbol), dest, dest.read_text().index(symbol, 0 if dest == path else dest.read_text().index("HLSLINCLUDE")))
                    if path.stem == "EndfieldOutlinePass":
                        for marker, owner in [("float hairAlphaMask", "Endfield_Hair"), ("float outAlpha = saturate", "Endfield_HairTranslucent"), ("int    skinMode", "Endfield_BodySkin")]:
                            line = text[:text.index(marker)].count("\n")
                            inactive = any(r["start"]["line"] <= line <= r["end"]["line"] for r in state["inactiveRegions"])
                            assert inactive == (dest.stem != owner and not (owner == "Endfield_BodySkin" and dest.stem == "Endfield_Face")), (marker, dest, inactive)
                            stats["branches"] += 1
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
