"""Incremental vs full graph behavior after edge, cycle and macro edits."""
import argparse
import statistics
import tempfile
import time
from pathlib import Path
from experiments.s2 import run as bench


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bin", type=Path)
    args = parser.parse_args()
    if args.bin:
        bench.s1.BIN = args.bin.resolve()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder).resolve()
        assets = root / "Assets"
        assets.mkdir()
        (root / "Packages").mkdir()
        left, right, shared, dep = [assets / f"{k}.hlsl" for k in ("Left", "Right", "Shared", "Dep")]
        shared.write_text("float f;")
        left.write_text('#include "Shared.hlsl"\n')
        right.write_text('#include "Dep.hlsl"\n')
        dep.write_text('#include "Left.hlsl"\n')
        for i in range(301):
            target = dep if i == 0 else shared
            (assets / f"Test{i}.shader").write_text(f'''Shader "Test{i}" {{
SubShader {{
Pass {{
HLSLPROGRAM
#pragma vertex V
#include "{target.name}"
float4 V(float4 p : POSITION) : SV_POSITION {{return p;}}
ENDHLSL
}}
}}
}}
''')
        s = bench.Session("s1", root)
        try:
            def count(path):
                return len(s.command("listContexts", uri=path.as_uri())["contexts"])

            samples = []
            for n in range(60):
                cycle = n % 2 == 0
                start = time.monotonic()
                s.open(dep, f'#include "{right.name if cycle else left.name}"\n')
                assert count(left) == int(not cycle)
                samples.append((time.monotonic() - start) * 1000)
                assert count(right) == int(cycle)
                assert count(shared) == 300 + int(not cycle)
            print("60 edits ms median/p95", round(statistics.median(samples), 3), round(sorted(samples)[56], 3))
        finally:
            s.close()


if __name__ == "__main__":
    main()
