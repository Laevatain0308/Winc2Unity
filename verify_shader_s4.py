"""Exercise the deployed Release pair on unsaved LRP overlays. Only temporary fixtures are written."""

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path

from experiments.s2 import run as bench


def check_disk():
    """A hot answer must survive neither an external edit nor a closed overlay."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        folder = root / "Assets"
        folder.mkdir()
        (root / "Packages").mkdir()
        host = folder / "Root.shader"
        header = folder / "Use.hlsl"
        dep = folder / "Types.hlsl"
        host.write_text("""Shader "Test" {
SubShader {
Pass {
Name "Main"
HLSLPROGRAM
#pragma vertex Vert
#pragma multi_compile _ A B C D E
#include "Use.hlsl"
ENDHLSL
}
}
}
""")
        code = '#include "Types.hlsl"\nfloat Vert(Data arg) { return arg.value; }\n'
        header.write_text(code)
        template = """#define PICK 0
#if PICK
struct Data { float value; };
#else
struct Data { half value; };
#endif
"""
        alt = template.replace("PICK 0", "PICK 1")
        dep.write_text(template)
        pos = bench.position(code, code.index("arg.value") + 4)
        s = bench.Session("s1", root)
        checks = 0
        try:
            s.open(host, host.read_text())
            s.open(header, code)

            def check(content):
                nonlocal checks
                index = (
                    content.index("value")
                    if content == alt
                    else content.rindex("value")
                )
                want = [bench.target(dep, content, index)]
                for flags in [[], ["A"], ["B"], ["C"], ["D"], ["E"]]:
                    s.set(header, flags, [])
                    got = s.definition(header, pos)
                    assert got == want, (flags, got, want)
                    checks += 1

            check(template)
            check(template)
            dep.write_text(alt)
            check(alt)
            s.open(dep, template)
            check(template)
            s.c.send(
                method="textDocument/didClose",
                params={"textDocument": {"uri": dep.as_uri()}},
            )
            check(alt)
            dep.write_text(template)
            check(template)
        finally:
            s.close()
        print("disk/overlay checks", checks)


def fresh(args):
    """Equal numbers of binds in fresh workers, with no variant warmup."""
    bench.args = args
    results = {"entry": [], "firstMember": [], "newEdits": []}
    for project, host_path, header_path, entry, marker, field in [
        (
            "MMD4Unity",
            "MMD/Runtime/Rendering/Shaders/MmdClassic.shader",
            "MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl",
            "MmdDepthVertex",
            "input.positionOS.xyz",
            "positionOS",
        ),
        (
            "LaevatainRenderPipeline",
            "Scripts/Rendering/Shader/Lit/Lit.shader",
            "Scripts/Rendering/Shader/Common/DepthOnlyPass.hlsl",
            "DepthOnlyVertex",
            "output.positionCS = TransformObjectToHClip",
            "positionCS",
        ),
    ]:
        root = bench.s1.PROJECTS / project
        host = root / "Assets" / host_path
        header = root / "Assets" / header_path
        src, txt = host.read_text(), header.read_text()
        pos = bench.position(
            src, src.index("#pragma vertex " + entry) + len("#pragma vertex ")
        )
        ref = bench.position(
            txt, txt.index(marker, txt.index(entry + "(")) + marker.index(field)
        )
        target = bench.target(header, txt, txt.index(entry + "("))
        member = bench.target(
            header,
            txt,
            txt.index(
                field,
                txt.index(
                    "struct MmdDepthAttributes"
                    if project == "MMD4Unity"
                    else "struct Varyings"
                ),
            ),
        )

        def save(s, group, start, ok, project=project):
            elapsed = (time.perf_counter_ns() - start) / 1e6
            rss = bench.rss(s.p.pid)
            results[group].append(
                {
                    "project": project,
                    "ok": ok,
                    "ms": elapsed,
                    "rssMiB": sum(rss) / 1024 if rss else None,
                }
            )

        for r in range(args.rounds):
            start = time.perf_counter_ns()
            s = bench.Session("s1", root)
            try:
                s.open(host, src)
                s.open(header, txt)
                ctx = s.command("listContexts", uri=header.as_uri())
                chosen = next(
                    x for x in ctx["contexts"] if x["label"] == host.name + ":DepthOnly"
                )
                s.command("setContext", uri=header.as_uri(), contextId=chosen["id"])
                save(s, "entry", start, s.definition(host, pos) == [target])
                start = time.perf_counter_ns()
                save(s, "firstMember", start, s.definition(header, ref) == [member])
                if r == args.rounds - 1 and project == "LaevatainRenderPipeline":
                    dep = host.parent / "LitInput.hlsl"
                    base = dep.read_text()
                    probe = txt + "\nfloat S4Read(S4Input arg) { return arg.probe; }\n"
                    probe_pos = bench.position(probe, probe.index("arg.probe") + 4)
                    s.open(header, probe)
                    for i in range(30):
                        changed = (
                            base
                            + f"\nstruct S4Input {{ float field{i}; float probe; }};\n"
                        )
                        start = time.perf_counter_ns()
                        s.open(dep, changed)
                        got = s.definition(header, probe_pos)
                        save(
                            s,
                            "newEdits",
                            start,
                            got
                            == [bench.target(dep, changed, changed.rindex("probe"))],
                        )
            finally:
                s.close()
    return results


def measure(args):
    bench.args = args
    root = bench.s1.PROJECTS / "LaevatainRenderPipeline"
    folder = root / "Assets/Scripts/Rendering/Shader"
    host = folder / "Lit/Lit.shader"
    head = folder / "Common/DepthOnlyPass.hlsl"
    dep = folder / "Lit/LitInput.hlsl"
    source, text, dependency = (p.read_text() for p in (host, head, dep))
    a, p, fade = bench.A, bench.P, "LOD_FADE_CROSSFADE"
    states = [[], [a], [a, p], [p], [a, fade], [a, p, fade]]
    fixed = bench.position(text, text.index("output.positionCS =") + 7)
    uv = bench.position(text, text.index("output.uv = TRANSFORM_TEX") + 7)
    view = bench.position(
        text, text.index("output.viewDirTS = GetViewDirectionTangentSpace") + 7
    )

    def field(name):
        return [
            bench.target(head, text, text.index(name, text.index("struct Varyings")))
        ]

    expected = field("positionCS")
    s = bench.Session("s1", root)
    records = {}

    def record(group, start, ok, **extra):
        elapsed = (time.perf_counter_ns() - start) / 1e6
        rss = bench.rss(s.p.pid)
        row = dict(ms=elapsed, ok=ok, rssMiB=sum(rss) / 1024 if rss else None, **extra)
        records.setdefault(group, []).append(row)
        if not ok:
            print(group, row, flush=True)

    try:
        s.open(host, source)
        s.open(head, text)
        ctx = s.command("listContexts", uri=head.as_uri())
        chosen = next(
            x for x in ctx["contexts"] if x["label"] == "Lit.shader:DepthOnly"
        )
        s.command("setContext", uri=head.as_uri(), contextId=chosen["id"])
        for n in (4, 6):
            for i in range(n * (args.rounds + 1)):
                flags = states[i % n]
                start = time.perf_counter_ns()
                current = s.set(head, flags, [])
                got = s.definition(head, fixed)
                matches = all(
                    current["keywords"].get(k, False) == (k in flags)
                    for k in (a, p, fade)
                )
                record(
                    f"warm{n}" if i < n else f"rotate{n}",
                    start,
                    got == expected and matches,
                    flags=flags,
                )
                # Check conditional targets outside the latency window.
                valid = s.definition(head, uv) == (
                    field("uv") if a in flags else []
                ) and s.definition(head, view) == (
                    field("viewDirTS") if a in flags and p in flags else []
                )
                records[f"warm{n}" if i < n else f"rotate{n}"][-1]["ok"] &= valid
        s.set(head, [], [])
        s.definition(head, fixed)
        for i in range(args.rounds * 2):
            # Actual declaration edit changes the expected UTF-16 column.
            changed = text.replace(
                "float4 positionCS", "float4" + " " * (2 + i % 3) + "positionCS"
            )
            start = time.perf_counter_ns()
            s.open(head, changed)
            got = s.definition(head, fixed)
            record(
                "declaration",
                start,
                got
                == [
                    bench.target(
                        head,
                        changed,
                        changed.index("positionCS", changed.index("struct Varyings")),
                    )
                ],
                got=got,
            )
        probe = text + "\nfloat S4Read(S4Input arg) { return arg.probe; }\n"
        pos = bench.position(probe, probe.index("arg.probe") + 4)
        s.open(head, probe)
        for i in range(args.rounds * 2):
            changed = (
                dependency + "\n" * (1 + i % 3) + "struct S4Input { float probe; };\n"
            )
            start = time.perf_counter_ns()
            s.open(dep, changed)
            got = s.definition(head, pos)
            record(
                "dependency",
                start,
                got == [bench.target(dep, changed, changed.rindex("probe"))],
                got=got,
            )
        for i in range(args.rounds * 2):
            # Same-length dependency edit flips the active declaration.
            changed = (
                dependency
                + f"\n#define S4_ACTIVE {i % 2}\n"
                + """struct S4Input {
#if S4_ACTIVE
float probe;
#else
half probe;
#endif
};
"""
            )
            start = time.perf_counter_ns()
            s.open(dep, changed)
            got = s.definition(head, pos)
            index = changed.index("probe") if i % 2 else changed.rindex("probe")
            record("macro", start, got == [bench.target(dep, changed, index)], got=got)
        # Different declaration on every edit. This cannot use the undo cache.
        for i in range(args.rounds * 2):
            changed = (
                dependency + f"\nstruct S4Input {{ float field{i}; float probe; }};\n"
            )
            start = time.perf_counter_ns()
            s.open(dep, changed)
            got = s.definition(head, pos)
            record(
                "distinct",
                start,
                got == [bench.target(dep, changed, changed.rindex("probe"))],
                got=got,
            )
            # Same-position declarations alone cannot expose a stale member set.
            if args.stress:
                fields = s.completion(head, pos)
                assert sorted(fields) == [f"field{i}", "probe"], fields
        for i in range(5 if args.stress else 1):
            if i:
                s.versions.pop(dep.as_uri())
                s.open(dep, changed)
                assert s.definition(head, pos) == [
                    bench.target(dep, changed, changed.rindex("probe"))
                ]
            start = time.perf_counter_ns()
            s.c.send(
                method="textDocument/didClose",
                params={"textDocument": {"uri": dep.as_uri()}},
            )
            got = s.definition(head, pos)
            record("restore", start, not got, got=got)
    finally:
        s.close()
    return records


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--rss", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--stress", action="store_true")
    parser.add_argument("--bin", type=Path)
    options = parser.parse_args()
    if options.bin:
        bench.s1.BIN = options.bin.resolve()
    if not options.fresh:
        check_disk()
    data = fresh(options) if options.fresh else measure(options)
    for k, rows in data.items():
        print(
            k,
            sum(x["ok"] for x in rows),
            len(rows),
            round(statistics.median(x["ms"] for x in rows), 2),
            round(max(x["rssMiB"] or 0 for x in rows), 1),
        )
    options.out.write_text(json.dumps(data, indent=2) + "\n")
    assert all(x["ok"] for rows in data.values() for x in rows)
