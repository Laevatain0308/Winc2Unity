"""Keep the consuming fragment fixed while mutating only the macro environment."""
import tempfile
from pathlib import Path
from experiments.s2 import run as bench


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        assets = root / "Assets"
        assets.mkdir()
        (root / "Packages").mkdir()
        host = assets / "Root.shader"
        dep = assets / "Flags.hlsl"
        header = assets / "Use.hlsl"
        host.write_text("""Shader "Test" {
SubShader {
Pass {
Name "Main"
HLSLPROGRAM
#pragma vertex Vert
#pragma multi_compile _ A B C D E
#include "Flags.hlsl"
#include "Use.hlsl"
ENDHLSL
}
}
}
""")
        code = """struct Data { float ALIAS; float JOIN(pi,ck); float extra; float value; };
float Vert(Data arg) { return arg.value; }
"""
        header.write_text(code)
        base = """#define ALIAS FIELD
#define JOIN(a,b) a##b
#if defined(A)
#define FIELD alpha
#elif defined(B)
#define FIELD beta
#else
#define FIELD other
#endif
"""
        dep.write_text(base)
        pos = bench.position(code, code.index("arg.value") + 4)
        dest = [bench.target(header, code, code.index("value"))]
        s = bench.Session("s1", root)
        try:
            s.open(host, host.read_text())
            s.open(header, code)
            for i, suffix in enumerate(["", "#define pick pasted\n#define extra changed\n",
                                        "#define pick pasted\n#undef pick\n", None]):
                if suffix is None:
                    s.c.send(method="textDocument/didClose", params={"textDocument": {"uri": dep.as_uri()}})
                elif suffix:
                    s.open(dep, base + suffix)
                for flag in ["A", "B", "C", "D", "E", "", "A"]:
                    s.set(header, [flag] if flag else [], [])
                    actual = set(s.completion(header, pos))
                    want = {"value", {"A": "alpha", "B": "beta"}.get(flag, "other")}
                    want.update(["pasted", "changed"] if i == 1 else ["pick", "extra"])
                    names = {"alpha", "beta", "other", "value", "pick", "pasted", "extra", "changed"}
                    assert actual & names == want, (i, flag, actual, want)
                    assert s.definition(header, pos) == dest
        finally:
            s.close()
    print("PASS 28 macro environments, completions and definitions")


if __name__ == "__main__":
    main()
