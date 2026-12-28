"""Measure unused speculative work and the cost of the next real request."""
import argparse
import time
from pathlib import Path
from experiments.s2 import run as bench


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path)
    args = bench.args = parser.parse_args()
    args.rss = True
    if args.bin:
        bench.s1.BIN = args.bin.resolve()
    root = bench.s1.PROJECTS / "LaevatainRenderPipeline"
    folder = root / "Assets/Scripts/Rendering/Shader"
    host = folder / "Lit/Lit.shader"
    head = folder / "Common/DepthOnlyPass.hlsl"
    text = head.read_text()
    a, p, fade = bench.A, bench.P, "LOD_FADE_CROSSFADE"
    states = [[], [a], [a, p], [p], [a, fade], [a, p, fade]]
    for _ in range(3):
        s = bench.Session("s1", root)
        try:
            s.open(host, host.read_text())
            s.open(head, text)
            ctx = s.command("listContexts", uri=head.as_uri())
            chosen = next(x for x in ctx["contexts"] if x["label"] == "Lit.shader:DepthOnly")
            s.command("setContext", uri=head.as_uri(), contextId=chosen["id"])
            time.sleep(1.2)
            samples = [round(sum(bench.rss(s.p.pid)) / 1024, 1)]
            for flags in states:
                result = s.set(head, flags, [])
                assert all(result["keywords"].get(k, False) == (k in flags) for k in (a, p, fade))
                time.sleep(0.45)
                samples.append(round(sum(bench.rss(s.p.pid)) / 1024, 1))
            pos = bench.position(text, text.index("output.viewDirTS = GetViewDirectionTangentSpace") + 7)
            target = bench.target(head, text, text.index("viewDirTS", text.index("struct Varyings")))
            start = time.monotonic()
            assert s.definition(head, pos) == [target]
            print("RSS MiB", samples, "F12 ms", round((time.monotonic() - start) * 1000, 2), flush=True)
        finally:
            s.close()


if __name__ == "__main__":
    main()
