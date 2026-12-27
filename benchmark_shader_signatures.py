"""Replay the real URP signature path in memory. No project files are written.

Run after cargo build --release in shader-lsp. Pass --baseline PATH to
alternate an earlier executable with the current one. RSS covers the LSP
process only. The first miss is timed after a successful call and typing.
"""
import argparse
from pathlib import Path
from statistics import median
import subprocess
from time import perf_counter

import verify_shader_s1 as s1


def measure():
    root = s1.PROJECTS / "MMD4Unity"
    path = root / "Assets/MMD/Runtime/Rendering/Shaders/MmdCommon.hlsl"
    if not path.is_file():
        raise FileNotFoundError(path)
    uri = path.as_uri()
    prefix = (
        '#include "Packages/com.unity.render-pipelines.universal/ShaderLibrary/Lighting.hlsl"\n'
        'half3 test(BRDFData brdf, InputData input) {\n    return '
    )
    client = s1.init_client(root)

    def rss():
        try:
            return int(subprocess.check_output(
                ["ps", "-p", str(client.p.pid), "-o", "rss="])) / 1024
        except (OSError, ValueError, subprocess.CalledProcessError):
            return float("nan")

    def edit(expr, version):
        text = prefix + expr + ");\n}\n"
        doc = {"uri": uri, "version": version}
        if version == 1:
            client.send(method="textDocument/didOpen", params={
                "textDocument": dict(doc, languageId="unity-hlsl", text=text)})
        else:
            client.send(method="textDocument/didChange", params={
                "textDocument": doc, "contentChanges": [{"text": text}]})
        return {"textDocument": {"uri": uri},
                "position": s1.pos_of(text, prefix + expr, len(prefix + expr)),
                "context": {"triggerKind": 3, "isRetrigger": True}}

    def query(params, expected):
        start = perf_counter()
        response = client.call("textDocument/signatureHelp", params)
        elapsed = (perf_counter() - start) * 1000
        assert len((response or {}).get("signatures", [])) == expected, response
        return elapsed

    try:
        call = "GlobalIllumination("
        params = edit(call, 1)
        # Drain didOpen without filling the declaration cache.
        client.call("textDocument/signatureHelp", {
            "textDocument": {"uri": uri}, "position": {"line": 0, "character": 0}})
        initial = rss()
        first = query(params, 5)
        hot = [query(params, 5) for _ in range(40)]
        growth = rss() - initial
        typing = []
        for version in range(2, 22):
            start = perf_counter()
            query(edit(call + "x" * version, version), 5)
            typing.append((perf_counter() - start) * 1000)
        params = edit("UnknownProbe(", 22)
        miss = query(params, 0)
        repeat = [query(params, 0) for _ in range(25)]
        return first, median(hot), sorted(hot)[37], growth, median(typing), miss, median(repeat)
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    builds = [("current", s1.BIN)]
    if args.baseline:
        builds.insert(0, ("baseline", args.baseline.resolve(strict=True)))
    print("build first_ms hot_ms hot_p95_ms rss_delta_MiB edit_ms miss_ms repeat_miss_ms")
    for _ in range(args.rounds):
        for label, s1.BIN in builds:
            print(label, *(f"{value:.3f}" for value in measure()), flush=True)
        builds.reverse()


if __name__ == "__main__":
    main()
