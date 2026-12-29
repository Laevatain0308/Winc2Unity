"""Paired EndField timings with unsaved changes only. Run with S2_WORKER for an alternate backend."""
import argparse
import json
import time
from pathlib import Path
from statistics import median
from experiments.s2 import run as b

def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path)
    parser.add_argument("--rss", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    args = b.args = parser.parse_args()
    if args.bin:
        b.s1.BIN = args.bin.resolve()
    root = b.s1.PROJECTS / "MMD4Unity"
    path = root / "Assets/MMDLocal/EndField/Shaders/Character/Skin/SkinLitForwardPass.hlsl"
    text = path.read_text()
    s = b.Session("s1", root)
    rows = {}
    def timed(name, action, source, needle, dest):
        pos = b.position(source, source.index(needle) + 1)
        start = time.perf_counter_ns()
        action()
        got = s.definition(path, pos)
        ms = (time.perf_counter_ns()-start)/1e6
        assert len(got)==1 and got[0][0]==dest, (name, got)
        rows.setdefault(name, []).append([ms, sum(b.rss(s.p.pid) or []) / 1024])
    try:
        s.open(path, text)
        s.command("setContext", uri=path.as_uri(), contextId="Endfield_BodySkin.shader:ForwardLit")
        keys = ["_MAIN_LIGHT_SHADOWS", "_MAIN_LIGHT_SHADOWS_CASCADE", "_SHADOWS_SOFT", "_SCREEN_SPACE_OCCLUSION"]
        states = [[], keys[:1], keys[1:2], keys[2:3], keys[3:], keys[1:3]]
        for n in range(4):
            for flags in states:
                def toggle():
                    enabled = s.set(path, flags, [])["keywords"]
                    assert all(bool(enabled.get(k)) == (k in flags) for k in keys), enabled
                timed("warm" if not n else "rotate", toggle, text, "UniversalFragmentPBR", "EndfieldLightingFunctions.hlsl")
        for i in range(20):
            expr = "input.uv" if i%2 else "input.uv.xy"
            edited = text.replace("InitializeSurfaceData(input.uv,", f"float2 local{i} = {expr};\n    InitializeSurfaceData(local{i},")
            assert edited != text
            timed("body", lambda:s.open(path, edited), edited, "InitializeSurfaceData", "SkinLitInput.hlsl")
            got = s.definition(path, b.position(edited, edited.index(f"local{i},")+1))
            assert got == [b.target(path, edited, edited.index(f"local{i} ="))], got
            timed("undo", lambda:s.open(path, text), text, "InitializeSurfaceData", "SkinLitInput.hlsl")
        # Each revision invalidates cached answers. Rotate before undoing,
        # so neither the previous answer nor a single warm variant suffices.
        for i in range(3):
            name = f"variantLocal{i}"
            edited = text.replace("InitializeSurfaceData(input.uv,",
                                  f"float2 {name} = input.uv;\n    InitializeSurfaceData({name},")
            s.open(path, edited)
            for flags in states:
                def rotate():
                    enabled = s.set(path, flags, [])["keywords"]
                    assert all(bool(enabled.get(k)) == (k in flags) for k in keys), enabled
                timed("edited_rotation", rotate, edited, "InitializeSurfaceData", "SkinLitInput.hlsl")
                got = s.definition(path, b.position(edited, edited.index(name + ",")+1))
                assert got == [b.target(path, edited, edited.index(name + " ="))], got
        args.out.write_text(json.dumps(rows))
        for name, data in rows.items():
            print(name, len(data), round(median(x for x,_ in data),2), round(max(r for _,r in data),1))
    finally:
        s.close()

if __name__ == "__main__":
    run()
