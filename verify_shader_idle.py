"""Measure first semantic query after idle and RSS during unique edits."""
import argparse
import time
import statistics
from experiments.s2 import run as bench


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=bench.Path)
    parser.add_argument("--rss", action="store_true")
    parser.add_argument("--rounds", type=int, default=5)
    args = bench.args = parser.parse_args()
    if args.bin:
        bench.s1.BIN = args.bin.resolve()
    root = bench.s1.PROJECTS / "MMD4Unity"
    folder = root / "Assets/MMDLocal/EndField/Shaders"
    header = folder / "ShaderLibrary/Passes/EndfieldOutlinePass.hlsl"
    text = header.read_text()
    host = folder / "Character/Hair/HairLitInput.hlsl"
    ref = bench.position(text, text.index("_OutlineWidth") + 1)
    expected = bench.target(host, host.read_text(), host.read_text().rindex("_OutlineWidth;"))
    samples = []

    def rss():
        return round(sum(bench.rss(s.p.pid) or []) / 1024, 1)

    for i in range(args.rounds):
        s = bench.Session("s1", root)
        try:
            s.open(header, text)
            contexts = s.command("listContexts", uri=header.as_uri())["contexts"]
            ctx = next(x for x in contexts if x["label"] == "Endfield_Hair.shader:ForwardOutline")
            s.command("setContext", uri=header.as_uri(), contextId=ctx["id"])
            time.sleep(1.2)
            before = rss()
            start = time.monotonic()
            assert s.definition(header, ref) == [expected]
            samples.append(round((time.monotonic() - start) * 1000, 2))
            print("first ms", samples[-1], "RSS MiB", before, rss(), flush=True)
            if i == args.rounds - 1:
                memory = []
                for j in range(30):
                    # Move the dependency declaration and change code on every edit.
                    prefix, marker, suffix = host.read_text().rpartition("float  _OutlineWidth;")
                    assert marker
                    source = prefix + (f"float aux{j};\n" + " " * (j + 1) + "float _OutlineWidth;") + suffix
                    assert source != host.read_text()
                    s.open(host, source)
                    assert s.definition(header, ref) == [bench.target(host, source, source.rindex("_OutlineWidth;"))]
                    memory.append(rss())
                time.sleep(5)
                print("30 edits RSS max/end/idle", max(memory), memory[-1], rss())
        finally:
            s.close()
    print("median", statistics.median(samples))


if __name__ == "__main__":
    main()
